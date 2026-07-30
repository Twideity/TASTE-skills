from __future__ import annotations
import html
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from .base import PRESENTATION_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError, checkpointed_details, clean, finish, looks_like_title, response, set_presentation_type, set_track, worker_count
from .shared import explicit_pdf, values_blob
from ..http import get, receipt

ID = "neurips"
SOURCE = "NeurIPS Proceedings"
FULLTEXT_IDENTIFIERS = ("doi",)
FULLTEXT_HOSTS = ("proceedings.neurips.cc", "papers.nips.cc")
FULLTEXT_OFFICIAL_KINDS = ("neurips_official_pdf",)
REQUIRED_METADATA_FIELDS = (*PRESENTATION_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES = (
    "metadata_pdf", "openalex_doi", "unpaywall_doi",
    "semantic_scholar_title", "hal_title", "arxiv_title",
)
FULLTEXT_IDENTITY_VALIDATOR = identity_validator(
    ID, identifiers=FULLTEXT_IDENTIFIERS, official_hosts=FULLTEXT_HOSTS,
    official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fallback_routes=FULLTEXT_FALLBACK_ROUTES,
)


def _title_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", clean(value).lower()).strip()


def _name_key(value: Any) -> str:
    text = html.unescape(html.unescape(clean(value))).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _author_key(authors: list[str], *, family_names: bool = False) -> tuple[str, ...]:
    names = [_name_key(value) for value in authors if _name_key(value)]
    if family_names:
        return tuple(sorted({name.rsplit(" ", 1)[-1] for name in names}))
    return tuple(sorted(names))


def _track_from_url(url: str) -> str:
    match = re.search(r"-Abstract-([^/]+)\.html(?:$|[?#])", url)
    if not match:
        return "Conference" if re.search(r"/paper_files/paper/2021/hash/[A-Za-z0-9]+-Abstract\.html(?:$|[?#])",url) else ""
    token = match.group(1)
    return {
        "Conference": "Conference",
        "Datasets_and_Benchmarks_Track": "Datasets and Benchmarks Track",
        "Position_Paper_Track": "Position Paper Track",
    }.get(token, clean(token.replace("_", " ")))


def _event_authors(event: dict[str, Any]) -> list[str]:
    values = event.get("authors") if isinstance(event.get("authors"), list) else []
    return [
        clean(value.get("fullname") if isinstance(value, dict) else value)
        for value in values
        if clean(value.get("fullname") if isinstance(value, dict) else value)
    ]


def _event_track(event: dict[str, Any]) -> str:
    source_url = clean(event.get("sourceurl"))
    group = unquote((parse_qs(urlparse(source_url).query).get("id") or [""])[0])
    token = group.rsplit("/", 1)[-1]
    return {
        "Conference": "Conference",
        "Datasets_and_Benchmarks_Track": "Datasets and Benchmarks Track",
        "Position_Paper_Track": "Position Paper Track",
    }.get(token, clean(token.replace("_", " ")))


def _presentation_type(event: dict[str, Any]) -> str:
    for value in (
        event.get("decision"),
        event.get("event_type") or event.get("eventtype"),
    ):
        label = clean(value).lower()
        if "oral" in label:
            return "oral"
        if "spotlight" in label or "highlight" in label:
            return "spotlight"
        if "poster" in label:
            return "poster"
    return ""


def _presentation_source(event: dict[str, Any]) -> str:
    decision = clean(event.get("decision")).lower()
    if any(label in decision for label in ("oral", "spotlight", "highlight", "poster")):
        return "neurips_official_virtual_decision"
    return "neurips_official_virtual_event_type"


def _official_poster_events(year: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    url = f"https://neurips.cc/static/virtual/data/neurips-{year}-orals-posters.json"
    event_response = response(url, timeout=120)
    payload = event_response.json()
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results:
        raise IncompleteCatalogError(f"NeurIPS {year} official presentation JSON has no results")
    events = [
        event for event in results
        if isinstance(event, dict)
        and (
            re.fullmatch(
                rf"/virtual/{year}/poster/\d+/?",
                urlparse(clean(event.get("virtualsite_url"))).path,
                re.I,
            )
            or (
                year == 2021
                and clean(event.get("eventtype")).lower() == "poster"
                and clean(event.get("sourceurl"))
                == "https://openreview.net/group?id=NeurIPS.cc/2021/Conference"
            )
        )
    ]
    event_ids = [clean(event.get("id")) for event in events]
    invalid = [
        clean(event.get("name")) or clean(event.get("id"))
        for event in events
        if not clean(event.get("id"))
        or not looks_like_title(event.get("name"))
        or not _event_authors(event)
        or not _presentation_type(event)
    ]
    if not events or invalid or len(event_ids) != len(set(event_ids)):
        raise IncompleteCatalogError(
            f"NeurIPS {year} official poster-base catalog is incomplete: "
            f"events={len(events)}, invalid={len(invalid)}, "
            f"duplicate_ids={len(event_ids) - len(set(event_ids))}, examples={invalid[:5]}"
        )
    event_receipt = receipt(event_response)
    event_receipt["poster_event_count"] = len(events)
    return events, event_receipt


def _event_indexes(events: list[dict[str, Any]]) -> tuple[dict[Any, list[dict[str, Any]]], ...]:
    by_title: dict[Any, list[dict[str, Any]]] = {}
    by_authors: dict[Any, list[dict[str, Any]]] = {}
    by_families: dict[Any, list[dict[str, Any]]] = {}
    for event in events:
        authors = _event_authors(event)
        track = _event_track(event)
        by_title.setdefault((_title_key(event.get("name")), track), []).append(event)
        by_authors.setdefault((_author_key(authors), track), []).append(event)
        by_families.setdefault((_author_key(authors, family_names=True), track), []).append(event)
    return by_title, by_authors, by_families


def _match_event(
    row: dict[str, Any],
    indexes: tuple[dict[Any, list[dict[str, Any]]], ...],
) -> tuple[dict[str, Any] | None, str]:
    track = clean(row.get("track"))
    authors = row.get("authors") if isinstance(row.get("authors"), list) else []
    keys = (
        ((_title_key(row.get("title")), track), "title"),
        ((_author_key(authors), track), "authors"),
        ((_author_key(authors, family_names=True), track), "author_families"),
    )
    for index, (key, basis) in zip(indexes, keys):
        matches = index.get(key) or []
        if key[0] and len(matches) == 1:
            return matches[0], basis
    return None, ""

def _extract_between_markers(text: str, start: str, markers: list[str]) -> str:
    index = text.lower().find(start.lower())
    if index < 0:
        return ""
    body = text[index + len(start):]
    positions = [body.lower().find(marker.lower()) for marker in markers]
    positions = [position for position in positions if position >= 0]
    if positions:
        body = body[:min(positions)]
    return "\n".join(line.strip() for line in body.splitlines() if line.strip()).strip()


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    """TASTE Finding's NeurIPS marker parser, adapted to our receipt schema."""
    detail_response = response(str(row["url"]), timeout=30)
    soup = BeautifulSoup(detail_response.text, "html.parser")
    text = soup.get_text("\n", strip=True)
    row["abstract"] = _extract_between_markers(text, "Abstract", [
        "\nVideo\n", "\nSpotlight\n", "\nPoster\n", "\nName Change Policy\n",
        "\nChat is not available", "\nSuccessful Page Load",
    ])
    row["authors"] = [
        clean(node.get("content"))
        for node in soup.find_all("meta", attrs={"name": "citation_author"})
        if clean(node.get("content"))
    ]
    pdf_meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
    row["pdf_url"] = urljoin(detail_response.url, clean(pdf_meta.get("content"))) if pdf_meta else ""
    doi_meta = soup.find("meta", attrs={"name": "citation_doi"})
    doi = clean(doi_meta.get("content")) if doi_meta else ""
    if doi:
        row.setdefault("identifiers", {})["doi"] = doi
    row.setdefault("metadata", {})["detail_receipt"] = receipt(detail_response)
    return row


def fetch_metadata(spec):
    year = int(spec["years"][0])
    list_response = None
    not_found = 0
    for list_url in (
        f"https://proceedings.neurips.cc/paper_files/paper/{year}",
        f"https://papers.nips.cc/paper_files/paper/{year}",
    ):
        try:
            candidate = get(list_url, timeout=90)
            if candidate.status_code == 404:
                not_found += 1
                continue
            candidate.raise_for_status()
            list_response = candidate
            break
        except Exception:
            continue
    if list_response is None:
        if not_found == 2:
            raise AuthoritativeEmptyCatalog(f"NeurIPS has no published proceedings catalog for {year}")
        raise RuntimeError(f"NeurIPS official proceedings index unavailable for {year}")
    soup = BeautifulSoup(list_response.text, "html.parser")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    discovered: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "")
        title = clean(anchor.get_text(" ", strip=True))
        old_conference_url=year==2021 and href.endswith("-Abstract.html")
        if ("-Abstract-" not in href and not old_conference_url) or not href.endswith(".html"):
            continue
        detail_url = urljoin(list_response.url, href)
        if detail_url in discovered:
            continue
        if not looks_like_title(title):
            continue
        discovered.add(detail_url)
        seen.add(detail_url)
        parent = anchor.find_parent("li")
        author_node = parent.select_one(".paper-authors") if parent else None
        authors = [
            clean(value)
            for value in re.split(
                r"\s*,\s*",
                author_node.get_text(" ", strip=True) if author_node else "",
            )
            if clean(value)
        ]
        row = {"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": detail_url, "pdf_url": "", "venue": "NeurIPS", "categories": [], "identifiers": {}, "metadata": {"official_index": list_response.url}}
        if not set_track(row, _track_from_url(detail_url), source="neurips_proceedings_url_suffix"):
            raise IncompleteCatalogError(f"NeurIPS {year} paper URL has no official track suffix: {detail_url}")
        rows.append(row)
    events, event_receipt = _official_poster_events(year)
    indexes = _event_indexes(events)
    matched_event_ids: set[str] = set()
    unmatched: list[str] = []
    for row in rows:
        event, match_basis = _match_event(row, indexes)
        if event is None:
            unmatched.append(row["title"])
            continue
        event_id = clean(event.get("id"))
        if event_id in matched_event_ids:
            raise IncompleteCatalogError(
                f"NeurIPS {year} presentation event matched more than one proceedings paper: {event_id}"
            )
        matched_event_ids.add(event_id)
        metadata = row.setdefault("metadata", {})
        metadata.update({
            "neurips_event_id": event_id,
            "neurips_virtual_url": urljoin("https://neurips.cc", clean(event.get("virtualsite_url"))),
            "neurips_event_source_url": clean(event.get("sourceurl")),
            "neurips_decision": clean(event.get("decision")),
            "presentation_identity_match": match_basis,
        })
        set_presentation_type(
            row,
            _presentation_type(event),
            source=_presentation_source(event),
        )
    if unmatched:
        raise IncompleteCatalogError(
            f"NeurIPS {year} proceedings papers do not map to one official poster-base event: "
            f"count={len(unmatched)}, examples={unmatched[:5]}"
        )
    event_receipt.update({
        "matched_proceedings_count": len(matched_event_ids),
        "non_proceedings_event_count": len(events) - len(matched_event_ids),
    })
    workers = worker_count(spec, 8)
    checkpointed_details(
        spec,
        rows,
        adapter="neurips_official_papers",
        enrich=_detail,
        workers=workers,
    )
    result, details = finish(
        spec, rows, adapter="neurips_official_papers",
        requests=[receipt(list_response), event_receipt],
        proof="official_neurips_proceedings_and_poster_event_catalogs_exhausted_and_all_details_enriched",
        discovered_count=len(discovered),
    )
    details["detail_parser"] = "taste_neurips_marker_parser"
    details["detail_workers"] = workers
    return result, details
def pdf_candidates(paper: dict[str, Any]):
    rows = explicit_pdf(paper, "neurips_official_pdf", SOURCE)
    for year, digest, track in re.findall(r"(?:papers\.nips\.cc|proceedings\.neurips\.cc)/paper_files/paper/(\d{4})/hash/([A-Za-z0-9]+)-Abstract-([^\"'<>\s/]+)\.html", values_blob(paper)):
        rows.append({"url": f"https://proceedings.neurips.cc/paper_files/paper/{year}/file/{digest}-Paper-{track}.pdf", "kind": "neurips_official_pdf", "official_source": SOURCE})
    return list({row["url"]: row for row in rows}.values())

CHANNEL = conference_channel(
    channel_id=ID, official_source=SOURCE, metadata_fetcher=fetch_metadata,
    metadata_schema=4, metadata_workers=8, pdf_workers=4,
    required_metadata_fields=REQUIRED_METADATA_FIELDS, pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,
    official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("proceedings.neurips.cc", "papers.nips.cc", "neurips.cc"),
    venue_tokens=("nips",), accepted_adapters=("neurips_official_papers",),
)
