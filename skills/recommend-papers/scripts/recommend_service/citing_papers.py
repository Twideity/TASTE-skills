"""Read papers that cite a verified Semantic Scholar graph record."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import quote

import requests

from .http import ServiceRequestDeferred, bounded_request_policy, get, semantic_scholar_headers
from .storage import now_iso

API = "https://api.semanticscholar.org/graph/v1/paper/"
S2_ID = re.compile(r"[0-9a-f]{40}", re.I)
ARXIV = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.-]*/[0-9]{7})(?:v[1-9][0-9]*)?", re.I)
DOI = re.compile(r"10\.[0-9]{4,9}/[^\s?#]+", re.I)


def _anchor_id(value):
    value = value.strip()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", value, flags=re.I)
    value = re.sub(r"^(?:https?://(?:www\.)?arxiv\.org/abs/|arxiv:|10\.48550/arxiv\.)", "", value, flags=re.I)
    if ARXIV.fullmatch(value):
        return "ARXIV", re.sub(r"v[0-9]+$", "", value.lower())
    if DOI.fullmatch(value):
        return "DOI", value.lower()
    if S2_ID.fullmatch(value):
        return "S2", value.lower()
    raise ValueError("Supply an arXiv ID, DOI, or 40-character Semantic Scholar paper ID")


def _fetch(identifier, suffix, params):
    with bounded_request_policy(max_attempts=3, max_wait_seconds=30, wall_timeout_seconds=65):
        response = get(API + quote(identifier, safe=":") + suffix, params=params,
                       headers=semantic_scholar_headers(), timeout=20)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("Unexpected Semantic Scholar graph response")
    return result


def _record(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("paperId"), str) or not S2_ID.fullmatch(raw["paperId"]):
        raise ValueError("missing or invalid Semantic Scholar paper ID")
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("missing title")
    sid = raw["paperId"].lower()
    ext = raw.get("externalIds") or {}
    if not isinstance(ext, dict):
        raise ValueError("invalid external IDs")
    ids = {"semantic_scholar_id": sid}
    if isinstance(ext.get("ArXiv"), str) and ARXIV.fullmatch(ext["ArXiv"]):
        ids["arxiv_id"] = re.sub(r"v[0-9]+$", "", ext["ArXiv"].lower())
    if isinstance(ext.get("DOI"), str) and DOI.fullmatch(ext["DOI"]):
        ids["doi"] = ext["DOI"].lower()
    url = "https://www.semanticscholar.org/paper/" + sid
    if "doi" in ids:
        url = "https://doi.org/" + ids["doi"]
    if "arxiv_id" in ids:
        url = "https://arxiv.org/abs/" + ids["arxiv_id"]
    published = raw.get("publicationDate")
    if published is not None:
        published = date.fromisoformat(published).isoformat()
    return {"identity": "semantic_scholar:" + sid, "identifiers": ids, "title": title,
            "abstract": raw.get("abstract") or "", "url": url, "venue": raw.get("venue") or "",
            "published": published or "", "year": raw.get("year"), "channel": "semantic-scholar"}


def citing_papers(identifier, since=None, until=None, page_size=100):
    if not 1 <= page_size <= 1000:
        raise ValueError("page size must be between 1 and 1000")
    start, end = (date.fromisoformat(v) if v else None for v in (since, until))
    since, until = (v.isoformat() if v else None for v in (start, end))
    if start and end and start > end:
        raise ValueError("since must be on or before until")
    kind, requested = _anchor_id(identifier)
    anchor_key = requested if kind == "S2" else kind + ":" + requested
    ids, anchor_title = {"semantic_scholar_id": requested}, None
    if kind != "S2":
        anchor = _record(_fetch(anchor_key, "", {"fields": "title,externalIds"}))
        ids, anchor_title = anchor["identifiers"], anchor["title"]
        if ids.get({"ARXIV": "arxiv_id", "DOI": "doi"}[kind]) != requested:
            raise ValueError("Semantic Scholar resolved a different or unconfirmed anchor identifier")
    params = {"fields": "title,externalIds,abstract,venue,year,publicationDate", "limit": page_size}
    if start or end:
        # S2 temporarily treats year-only publications as January 1 in this filter.
        params["publicationDateOrYear"] = f"{start.year if start else ''}:{end.year if end else ''}"
    scope = {"relation": "citations", "requested_id": identifier, "anchor": ids,
             "anchor_title": anchor_title, "page_size": page_size, "request_filter": params.get("publicationDateOrYear")}
    rows, seen, gaps = [], set(), []
    offset, pages, unknown_dates = 0, 0, 0
    while True:
        try:
            page = _fetch(ids["semantic_scholar_id"], "/citations", {**params, "offset": offset})
            data = page.get("data")
            if type(page.get("offset")) is not int or page["offset"] != offset or not isinstance(data, list) or len(data) > page_size:
                raise ValueError(f"invalid page at offset {offset}")
            pages += 1
            unique_before = len(seen)
            for pos, link in enumerate(data, offset):
                try:
                    row = _record(link.get("citingPaper") if isinstance(link, dict) else None)
                except (TypeError, ValueError) as exc:
                    gaps.append(f"row {pos}: {exc}")
                    continue
                if row["identity"] in seen:
                    gaps.append(f"row {pos}: repeated citing paper {row['identity']}")
                    continue
                seen.add(row["identity"])
                day = row["published"]
                if day and ((since and day < since) or (until and day > until)):
                    continue
                unknown_dates += not day
                rows.append(row)
            following = page.get("next")
            if following is None and len(data) < page_size:
                break
            expected = offset + len(data)
            if following is not None and (type(following) is not int or following != expected or not data):
                raise ValueError(f"noncontiguous next offset {following!r} after {offset}")
            if len(seen) == unique_before:
                raise ValueError(f"page at offset {offset} has no new valid citing identities")
            offset = expected
        except (requests.RequestException, ServiceRequestDeferred, ValueError) as exc:
            gaps.append(f"citation page {offset}: {exc}")
            break
    status = ("partial" if rows else "error") if gaps else "complete"
    return {"status": status, "source": "semantic-scholar", "scope": scope,
            "date_field": "Semantic Scholar publicationDate; unknown days retained for verification. First public dates and missing index edges require original sources.",
            "since": since, "until": until, "fetched_at": now_iso(), "pages": pages, "returned": len(rows),
            "pagination_complete": not gaps, "record_gaps": gaps,
            "coverage": {"citing_papers_with_unknown_date": unknown_dates,
                         "scope": "Only the citing records returned by the index. A year filter may omit records with missing or incorrect indexed years."},
            "papers": rows}
