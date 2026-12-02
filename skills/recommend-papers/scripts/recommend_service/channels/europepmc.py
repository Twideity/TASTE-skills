"""Free journal/preprint discovery through the official Europe PMC API.

Completeness refers to the explicit query at retrieval time, not the whole field.
See https://europepmc.org/RestfulWebService for the cursor and core contracts.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .base import Channel, FullTextCachePolicy, FullTextPolicy, MetadataPolicy
from .runtime import assert_required_metadata, clean
from ..http import get, receipt
from ..storage import METADATA_CACHE_ROOT, now_iso, read_json, stable_hash, write_json

ID = "europepmc"
API = "https://www.ebi.ac.uk/europepmc/webservices/rest"
METADATA_SCHEMA = 1
DATE_FIELDS = {"FIRST_PDATE", "FIRST_IDATE", "UPDATE_DATE"}
# Missing indexed abstracts/authors stay visible; absence in an index is not
# evidence that the publisher supplied none. Never invent those fields.
REQUIRED_METADATA_FIELDS = ("title", "url", "identifiers.europepmc_id")


def search_query(spec: dict[str, Any]) -> str:
    query = clean(spec.get("query"))
    field = clean(spec.get("date_field") or "FIRST_PDATE").upper()
    if not query or field not in DATE_FIELDS:
        raise ValueError("Europe PMC requires query and date_field FIRST_PDATE, FIRST_IDATE or UPDATE_DATE")
    start = date.fromisoformat(clean(spec.get("start_date")))
    end = date.fromisoformat(clean(spec.get("end_date")))
    if start > end or end > datetime.now(timezone.utc).date():
        raise ValueError("Europe PMC requires an ordered date range ending no later than today (UTC)")
    return f"({query}) AND {field}:[{start.isoformat()} TO {end.isoformat()}]"


def metadata_cache_path(spec: dict[str, Any]) -> Path:
    return METADATA_CACHE_ROOT / ID / f"{stable_hash(search_query(spec))}.json"


def _record(item: dict[str, Any]) -> dict[str, Any]:
    from ..metadata import normalize

    source, identifier = clean(item.get("source")), clean(item.get("id"))
    if not re.fullmatch(r"[A-Z]+", source) or not re.fullmatch(r"[A-Za-z0-9.]+", identifier):
        raise RuntimeError("Europe PMC returned an invalid source/id pair")
    authors, author_affiliations = [], []
    for author in (item.get("authorList") or {}).get("author") or []:
        if isinstance(author, dict):
            name = clean(f"{author.get('firstName') or ''} {author.get('lastName') or ''}")
            authors.append(name or clean(author.get("fullName") or author.get("collectiveName")))
            details = (author.get("authorAffiliationDetailsList") or {}).get("authorAffiliation") or []
            affiliations = [clean(detail.get("affiliation")) for detail in details if isinstance(detail, dict) and clean(detail.get("affiliation"))]
            if affiliations:
                author_affiliations.append({"author": authors[-1], "affiliations": affiliations})
    if not any(authors) and clean(item.get("authorString")):
        authors = [clean(name) for name in item["authorString"].split(",")]
    abstract = BeautifulSoup(str(item.get("abstractText") or ""), "html.parser").get_text(" ", strip=True)
    journal_info = item.get("journalInfo") or {}
    journal = journal_info.get("journal") or {}
    types = (item.get("pubTypeList") or {}).get("pubType") or []
    full_text_urls = (item.get("fullTextUrlList") or {}).get("fullTextUrl") or []
    pdf_urls = [clean(link.get("url")) for link in full_text_urls if isinstance(link, dict) and link.get("documentStyle") == "pdf" and link.get("availabilityCode") in {"OA", "F"}]
    paper=normalize({
        "channel": ID,
        "title": clean(BeautifulSoup(str(item.get("title") or ""),"html.parser").get_text("",strip=False)),
        "abstract": abstract,
        "authors": [name for name in authors if name],
        "published": clean(item.get("firstPublicationDate")),
        "published_date_type": "indexed_first_publication",
        "updated": clean(item.get("dateOfRevision")),
        "first_indexed": clean(item.get("firstIndexDate")),
        "year": int(item["pubYear"]) if str(item.get("pubYear", "")).isdigit() else None,
        "venue": clean(journal.get("title")) or clean((item.get("bookOrReportDetails") or {}).get("publisher")) or source,
        "url": f"https://europepmc.org/article/{source}/{identifier}",
        "pdf_url": next(iter(pdf_urls), ""),
        "version": clean(item.get("versionNumber")),
        "identifiers": {
            "europepmc_id": f"{source}/{identifier}",
            "doi": clean(item.get("doi")).lower(),
            "pmid": clean(item.get("pmid")),
            "pmcid": clean(item.get("pmcid")),
        },
        "metadata": {
            "index_source": source,
            "index_id": identifier,
            "journal_issns": sorted({clean(journal.get(k)).upper() for k in ("issn","essn") if clean(journal.get(k))}),
            "abstract_status": "available" if abstract else "not_supplied_by_index",
            "publication_types": types,
            "is_preprint": source == "PPR" or "preprint" in str(types).lower(),
            "is_retracted": any(re.sub(r"\s+", "", str(t)).lower() == "retractedpublication" for t in types),
            "cited_by_count": item.get("citedByCount"),
            "citation_source": "Europe PMC",
            "is_open_access": item.get("isOpenAccess") == "Y",
            "full_text_urls": full_text_urls,
            "publication_status": clean(item.get("publicationStatus")),
            "publication_date_warning": "Europe PMC can estimate FIRST_PDATE for incomplete dates. Verify the original online/issue or native preprint date before reporting an exact release day.",
            "author_affiliations": author_affiliations,
            "corrections": item.get("commentCorrectionList") or {},
            "versions": item.get("versionList") or {},
        },
    }, ID)
    dates = paper["metadata"].setdefault("publication_dates", [])
    online = clean(item.get("electronicPublicationDate"))
    if paper.get("published_precision") == "day" and paper["published"] != online:
        # Keep the index value for discovery. Its YYYY-MM-DD format alone does not establish the day.
        paper["published_precision"] = dates[0]["precision"] = "unknown"
    for kind, value in (("indexed_electronic_publication", online),
                        ("indexed_issue_label", clean(journal_info.get("dateOfPublication")))):
        if value:
            dates.append({"kind": kind, "value": value, "source": paper["url"]})
    for correction in (item.get("commentCorrectionList") or {}).get("commentCorrection") or []:
        if isinstance(correction, dict) and clean(correction.get("source")) and clean(correction.get("id")):
            paper["metadata"].setdefault("related_versions", []).append({
                "relationship": clean(correction.get("type")) or "indexed_relation",
                "identity": f"europepmc_id:{clean(correction['source'])}/{clean(correction['id'])}",
                "source": paper["url"],
            })
    from ..article_types import indexed_type
    indexed_type(paper)
    return paper


def validate_cache(payload: dict[str, Any], spec: dict[str, Any]):
    papers = payload.get("papers")
    proof = payload.get("receipt") or {}
    if not isinstance(papers, list) or not isinstance(proof, dict):
        return False, {"reason": "missing_papers"}
    try:
        if papers:
            assert_required_metadata(ID, papers, REQUIRED_METADATA_FIELDS)
    except RuntimeError:
        return False, {"reason": "missing_required_fields"}
    identities = [row.get("identifiers", {}).get("europepmc_id") for row in papers]
    valid = bool(
        payload.get("schema_version") == METADATA_SCHEMA
        and payload.get("channel") == ID
        and payload.get("query") == search_query(spec)
        and proof.get("query") == payload.get("query")
        and proof.get("status") == "complete"
        and proof.get("exhausted") is True
        and proof.get("truncated") is False
        and proof.get("exhaustion_proof") == "unique_source_ids_reached_hit_count"
        and isinstance(proof.get("server_total"), int)
        and proof["server_total"] == len(papers) == len(set(identities))
    )
    return valid, {"reason": "query_count_and_identity_match" if valid else "query_or_exhaustion_mismatch"}


def fetch_metadata(spec: dict[str, Any]):
    # An index can move during a cursor scan. Restart once from the beginning;
    # never narrow the user's query or accept a partial set to hide the drift.
    try:
        return _fetch_metadata_once(spec)
    except RuntimeError as exc:
        if not any(token in str(exc) for token in ("hitCount changed", "duplicate result during pagination", "incomplete pagination")):
            raise
        rows, proof = _fetch_metadata_once({**spec, "_cache_policy": "refresh"})
        proof["snapshot_restart"] = {"attempts": 1, "reason": str(exc)}
        payload = read_json(Path(proof["cache_path"]))
        payload["receipt"]["snapshot_restart"] = proof["snapshot_restart"]
        write_json(Path(proof["cache_path"]), payload)
        return rows, proof


def _fetch_metadata_once(spec: dict[str, Any]):
    from ..metadata import _cache_fresh

    query = search_query(spec)
    path = metadata_cache_path(spec)
    policy = spec.get("_cache_policy", "reuse")
    max_age = float(spec.get("_metadata_cache_max_age_days", 7))
    cached = read_json(path, {})
    if policy != "refresh" and CHANNEL.validate_cache(cached, spec)[0] and (policy == "only" or _cache_fresh(cached, max_age)):
        return cached["papers"], {**cached["receipt"], "cache_status": "hit", "cache_path": str(path)}
    if policy == "only":
        raise FileNotFoundError("No usable Europe PMC query cache")
    rows, requests, seen_ids, seen_cursors = [], [], set(), set()
    cursor, total = "*", None
    while True:
        if cursor in seen_cursors:
            raise RuntimeError("Europe PMC repeated a pagination cursor")
        seen_cursors.add(cursor)
        response = get(f"{API}/search", params={"query": query, "format": "json", "resultType": "core", "pageSize": 100, "cursorMark": cursor})
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or "errCode" in data or "error" in data or not str(data.get("hitCount", "")).isdigit():
            raise RuntimeError("Europe PMC application error or missing hitCount")
        page_total = int(data["hitCount"])
        if total is not None and page_total != total:
            raise RuntimeError("Europe PMC hitCount changed during pagination; reacquire the snapshot")
        total = page_total
        items = (data.get("resultList") or {}).get("result")
        if not isinstance(items, list):
            raise RuntimeError("Europe PMC response lacks resultList.result")
        for item in items:
            if not isinstance(item, dict):
                raise RuntimeError("Europe PMC returned a malformed record")
            row = _record(item)
            key = row["identifiers"]["europepmc_id"]
            if key in seen_ids:
                raise RuntimeError(f"Europe PMC duplicate result during pagination: {key}")
            seen_ids.add(key)
            rows.append(row)
        requests.append({**receipt(response), "cursor": cursor, "count": len(items)})
        if len(rows) == total:
            break
        next_cursor = clean(data.get("nextCursorMark"))
        if len(rows) > total or not items or not next_cursor or next_cursor == cursor:
            raise RuntimeError(f"Europe PMC incomplete pagination: expected={total}, fetched={len(rows)}")
        cursor = next_cursor
    if rows:
        assert_required_metadata(ID, rows, REQUIRED_METADATA_FIELDS)
    proof = {
        "status": "complete", "query": query, "coverage_scope": "query_snapshot",
        "snapshot_as_of": now_iso(), "date_field": clean(spec.get("date_field") or "FIRST_PDATE").upper(),
        "server_total": total, "count": len(rows), "exhausted": True, "truncated": False,
        "exhaustion_proof": "unique_source_ids_reached_hit_count", "requests": requests,
        "missing_abstract_count": sum(not row["abstract"] for row in rows),
    }
    payload = {"schema_version": METADATA_SCHEMA, "channel": ID, "query": query, "fetched_at": proof["snapshot_as_of"], "papers": rows, "receipt": proof}
    if not CHANNEL.validate_cache(payload, spec)[0]:
        raise RuntimeError("Europe PMC query cache failed validation")
    write_json(path, payload)
    return rows, {**proof, "cache_status": "refreshed", "cache_path": str(path)}


def cache_identity(paper: dict[str, Any]) -> dict[str, str]:
    ids = paper.get("identifiers") or {}
    if not clean(ids.get("europepmc_id")):
        raise ValueError("Europe PMC full text requires an indexed source/id")
    return {"channel": ID, "europepmc_id": clean(ids["europepmc_id"]), "doi": clean(ids.get("doi")).lower(), "pmcid": clean(ids.get("pmcid")), "updated": clean(paper.get("updated")), "version": clean(paper.get("version"))}


def neighbors(source: str, identifier: str, relation: str = "references", *, refresh: bool = False):
    """Retrieve the complete indexed citation/reference list, not a top-k sample."""
    from ..metadata import _cache_fresh

    source, identifier = clean(source).upper(), clean(identifier)
    if not re.fullmatch(r"[A-Z]+", source) or not re.fullmatch(r"[A-Za-z0-9.]+", identifier) or relation not in {"references", "citations"}:
        raise ValueError("neighbors requires a Europe PMC source/id and references or citations")
    path = METADATA_CACHE_ROOT / ID / "neighbors" / f"{source}_{identifier}_{relation}.json"
    scope = {"source": source, "id": identifier, "relation": relation}
    payload = read_json(path, {})
    if not (not refresh and payload.get("schema_version") == 1 and payload.get("scope") == scope and payload.get("status") == "complete" and isinstance(payload.get("records"), list) and payload.get("server_total") == len(payload["records"]) and payload.get("exhaustion_proof") == "graph_record_count_reached_hit_count" and _cache_fresh(payload, 1)):
        records, requests, seen = [], [], set()
        page, total = 1, None
        field = "reference" if relation == "references" else "citation"
        while True:
            response = get(f"{API}/{source}/{identifier}/{relation}", params={"format": "json", "pageSize": 100, "page": page})
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or "errCode" in data or not str(data.get("hitCount", "")).isdigit():
                raise RuntimeError("Europe PMC graph response is an error or lacks hitCount")
            page_total = int(data["hitCount"])
            if total is not None and total != page_total:
                raise RuntimeError("Europe PMC graph count changed during pagination")
            total = page_total
            items = (data.get(f"{field}List") or {}).get(field, [] if total == 0 else None)
            if not isinstance(items, list):
                raise RuntimeError("Europe PMC graph response lacks its record list")
            for item in items:
                if not isinstance(item, dict):
                    raise RuntimeError("Malformed Europe PMC graph record")
                key = (clean(item.get("source")), clean(item.get("id"))) if item.get("id") else ("unresolved", clean(item.get("citedOrder")), clean(item.get("title")))
                if key in seen:
                    raise RuntimeError("Europe PMC graph repeated an edge; pagination is incomplete")
                seen.add(key)
                records.append(item)
            requests.append({**receipt(response), "page": page, "count": len(items)})
            if len(records) == total:
                break
            if not items or len(records) > total:
                raise RuntimeError("Europe PMC graph pagination did not match hitCount")
            page += 1
        payload = {"schema_version": 1, "scope": scope, "status": "complete", "fetched_at": now_iso(), "server_total": total, "records": records, "requests": requests, "exhaustion_proof": "graph_record_count_reached_hit_count"}
        write_json(path, payload)
    return {"status": "complete", "scope": scope, "count": len(payload["records"]), "unresolved_identifier_count": sum(not row.get("id") for row in payload["records"]), "snapshot_as_of": payload["fetched_at"], "records_path": str(path), "exhaustion_proof": payload["exhaustion_proof"], "sample": payload["records"][:5]}


def pdf_candidates(paper: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = paper.get("metadata") or {}
    # Native preprint adapters own exact-version PDF checks.
    if metadata.get("is_preprint") is True:
        return []
    from ..pmc_cloud import pdf_candidates as cloud_candidates,WEBSITE_HOSTS
    return cloud_candidates(paper,"europepmc_cloud_pdf") + [{"url": clean(link.get("url")), "kind": "europepmc_indexed_oa_pdf", "official_source": "Europe PMC indexed open-access locator"} for link in metadata.get("full_text_urls") or [] if isinstance(link, dict) and link.get("documentStyle") == "pdf" and link.get("availabilityCode") in {"OA", "F"} and clean(link.get("url")).startswith("https://") and urlparse(link["url"]).hostname not in WEBSITE_HOSTS]


def resolve_fulltext_paper(paper):
    """Bind an indexed bioRxiv record to native DOI/version before cache lookup."""
    from ..metadata import _biorxiv_item, deduplicate
    from ..http import bounded_request_policy

    if not (paper.get("metadata") or {}).get("is_preprint"):
        # The bibliographic index can omit a free PDF link while its publisher
        # already exposes one. Reuse the same DOI-checked journal acquisition.
        from ..journal_catalog import JOURNALS
        from .journal import resolve_paper as resolve_journal
        import copy
        doi=clean((paper.get("identifiers") or {}).get("doi")).lower()
        for source,info in JOURNALS.items():
            prefix="10.1126/" if source=="science" else "10.1038/"
            observed={clean(x).upper() for x in (paper.get("metadata") or {}).get("journal_issns",[]) if clean(x)}
            expected={clean(x).upper() for x in info.get("issns",[])}
            names={info["title"].casefold(),*(x.casefold() for x in info.get("aliases",[]))}
            journal_match=bool(observed & expected) if observed else clean(paper.get("venue")).casefold() in names
            if not journal_match or not doi.startswith(prefix):continue
            native=copy.deepcopy(paper);native["channel"]="journal";meta=native.setdefault("metadata",{})
            meta["journal_source"]=source
            meta["resolved_from_index"]={"channel":ID,"europepmc_id":paper["identifiers"].get("europepmc_id"),"doi":doi,"url":paper.get("url")}
            native["pdf_url"]=("https://www.science.org/doi/pdf/"+doi if source=="science" else "https://www.nature.com/articles/"+doi.split("/",1)[1]+".pdf")
            meta["pdf_candidates"]=[item["url"] for item in pdf_candidates(paper)]
            return resolve_journal(native)
        if (paper.get("identifiers") or {}).get("pmcid"):
            from ..pmc_cloud import enrich
            return enrich(paper)
        return paper
    if clean(paper.get("venue")).lower() != "biorxiv":
        return paper
    doi = clean((paper.get("identifiers") or {}).get("doi"))
    if not re.fullmatch(r"10\.\d{4,9}/[A-Za-z0-9._-]+", doi):
        raise ValueError("Indexed bioRxiv preprint has no usable native DOI")
    with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=45):
        response = get(f"https://api.biorxiv.org/details/biorxiv/{doi}", timeout=30)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("messages") or payload["messages"][0].get("status") != "ok" or not isinstance(payload.get("collection"), list):
        raise RuntimeError("bioRxiv DOI resolution failed; no native version is proven")
    key = lambda value: "".join(c.casefold() for c in re.sub(r"<[^>]+>", "", clean(value)) if c.isalnum())
    indexed_version = clean(paper.get("version"))
    if indexed_version and not re.fullmatch(r"[1-9]\d*", indexed_version):
        raise RuntimeError("Indexed bioRxiv version is not a supported native version number; retain the evidence gap")
    matches = [item for item in payload["collection"] if clean(item.get("doi")).lower() == doi.lower()
               and str(item.get("version", "")).isdigit()
               and (clean(item.get("version")) == indexed_version if indexed_version
                    else clean(item.get("date")) == clean(paper.get("published")))
               and key(item.get("title")) == key(paper.get("title"))]
    exact = [item for item in matches if key(item.get("abstract")) == key(paper.get("abstract"))]
    if exact:
        matches = exact
    if len(matches) != 1:
        raise RuntimeError("Indexed bioRxiv record does not resolve to one native DOI/title/version or date match; retain the evidence gap")
    native = _biorxiv_item(matches[0])
    native["channel"] = "biorxiv"
    # Resolution changes the owning full-text route, not the evidence already
    # observed in the index. Keep status/correction observations alongside the
    # exact native version; retain its title and abstract as one source.
    merged = deduplicate([paper, native])
    if len(merged) != 1 or merged[0].get("channel") != "biorxiv":
        raise RuntimeError("Indexed bioRxiv identity conflicts with the resolved native record")
    native = merged[0]
    native["metadata"]["resolved_from_index"] = {"channel": ID, "identity": paper.get("identity"), "url": paper.get("url"), "published": paper.get("published"), "version": indexed_version, "matched_by": "exact_doi_title_version" if indexed_version else "exact_doi_title_date", "request": receipt(response)}
    if "metadata_evaluation" in paper:
        native["metadata_evaluation"] = paper["metadata_evaluation"]
    return native


def validate_fulltext_identity(paper: dict[str, Any], text: str, attempt: dict[str, Any], baseline_ok: bool):
    if attempt.get("kind")=="europepmc_cloud_pdf":
        from ..pmc_cloud import validate_pdf_identity
        accepted,proof=validate_pdf_identity(paper,text,attempt,baseline_ok)
        return accepted,{"channel":ID,**proof}
    ids = paper.get("identifiers") or {}
    observed = attempt.get("article_identifiers") or {}
    expected_pmc = clean(ids.get("pmcid")).upper()
    expected_doi = clean(ids.get("doi")).lower()
    if attempt.get("kind") in {"europepmc_indexed_oa_pdf","europepmc_cloud_pdf"}:
        requested = clean(attempt.get("requested_url") or attempt.get("url"))
        bound_locator = requested in {item["url"] for item in pdf_candidates(paper)}
        front_dois = re.findall(r"10\.\d{4,9}/[^\s<>\"]+", text[:12000].lower())
        doi_match = bool(expected_doi and any(value.rstrip(".,;)") == expected_doi for value in front_dois))
        accepted = bool(baseline_ok and bound_locator and doi_match)
        return accepted, {"channel": ID, "indexed_free_locator_match": bound_locator, "front_matter_doi_match": doi_match, "accepted": accepted}
    pmc = clean(observed.get("pmcid")).upper()
    doi = clean(observed.get("doi")).lower()
    parsed = urlparse(clean(attempt.get("url")))
    locator = bool(re.fullmatch(r"/europepmc/webservices/rest/PMC\d+/fullTextXML", parsed.path))
    match = (bool(expected_pmc and expected_pmc == pmc) or bool(expected_doi and expected_doi == doi))
    conflict = bool((expected_pmc and pmc and expected_pmc != pmc) or (expected_doi and doi and expected_doi != doi))
    accepted = bool(baseline_ok and attempt.get("kind") == "europepmc_fulltext_xml" and parsed.hostname == "www.ebi.ac.uk" and locator and attempt.get("has_article_body") is True and match and not conflict)
    return accepted, {"channel": ID, "exact_article_identifier_match": match, "conflicting_identifier": conflict, "has_article_body": attempt.get("has_article_body") is True, "accepted": accepted}


CHANNEL = Channel(
    id=ID, kind="index", official_source="Europe PMC",
    paper_matcher=lambda paper: clean(paper.get("channel")) == ID,
    metadata=MetadataPolicy(fetcher=fetch_metadata, schema=METADATA_SCHEMA, workers=1, cache_validator=validate_cache, cache_path=metadata_cache_path, required_fields=REQUIRED_METADATA_FIELDS),
    fulltext=FullTextPolicy(workers=2, candidates=pdf_candidates, identity_validator=validate_fulltext_identity, html_policy=lambda paper, url: (False, "Use indexed free PDFs or identity-checked PMC JATS XML, not an index landing page"), official_candidate_kinds=("europepmc_fulltext_xml", "europepmc_indexed_oa_pdf","europepmc_cloud_pdf"), fallback_routes=(), allow_pmc_xml=True, resolve_paper=resolve_fulltext_paper),
    fulltext_cache=FullTextCachePolicy(schema=2, identity_builder=cache_identity, alias_builder=lambda paper: [f"channel:{ID}|europepmc_id:{cache_identity(paper)['europepmc_id']}"], matcher=lambda paper, cached: cache_identity(paper) == cache_identity(cached)),
)
