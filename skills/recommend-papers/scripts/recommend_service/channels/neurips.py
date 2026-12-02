from __future__ import annotations
import html
import json
import re
from datetime import datetime, timezone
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
SOURCE = "NeurIPS Proceedings / Official Virtual Catalog"
FULLTEXT_IDENTIFIERS = ("doi", "openreview_id")
FULLTEXT_HOSTS = ("proceedings.neurips.cc", "papers.nips.cc", "openreview.net")
FULLTEXT_OFFICIAL_KINDS = ("neurips_official_pdf", "neurips_openreview_pdf")
REQUIRED_METADATA_FIELDS = (*PRESENTATION_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES = (
    "metadata_pdf", "openalex_doi", "unpaywall_doi",
    "semantic_scholar_title", "hal_title", "arxiv_title", "openreview_authenticated",
)
_BASE_FULLTEXT_VALIDATOR = identity_validator(
    ID, identifiers=FULLTEXT_IDENTIFIERS, official_hosts=FULLTEXT_HOSTS,
    official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fallback_routes=FULLTEXT_FALLBACK_ROUTES,
)


def FULLTEXT_IDENTITY_VALIDATOR(paper, text, attempt, baseline_ok):
    if clean(attempt.get("kind")) == "neurips_openreview_pdf":
        expected = clean((paper.get("identifiers") or {}).get("openreview_id"))
        parsed = urlparse(clean(attempt.get("url") or attempt.get("requested_url")))
        if not expected or parsed.hostname != "openreview.net" or parsed.path != "/pdf" or (parse_qs(parsed.query).get("id") or [""])[0] != expected:
            return False, {"channel": ID, "reason": "openreview_pdf_identity_mismatch"}
    accepted,audit=_BASE_FULLTEXT_VALIDATOR(paper,text,attempt,baseline_ok)
    if accepted or attempt.get("kind")!="neurips_official_pdf" or not audit.get("official_route"):
        return accepted,audit
    # The proceedings metadata and its canonical PDF can retain different titles.
    # Only the same publisher file ID/year, with corroborating authors and front
    # abstract, can use this route; unrelated URLs and fallback PDFs cannot.
    from ..fulltext import _best_full_text_title,_front_abstract_agreement,_author_family_tokens
    landing=urlparse(clean(paper.get("url")));pdf=urlparse(clean(attempt.get("url") or attempt.get("requested_url")))
    year=re.escape(str(paper.get("year")))
    article=re.fullmatch(r"/paper_files/paper/"+year+r"/hash/([a-f0-9]{32})-Abstract(?:-[^/]+)?[.]html",landing.path)
    document=re.fullmatch(r"/paper_files/paper/"+year+r"/file/([a-f0-9]{32})-Paper(?:-[^/]+)?[.]pdf",pdf.path)
    detail=(paper.get("metadata") or {}).get("detail_receipt") or {}
    bound=bool(article and document and article.group(1)==document.group(1)
               and landing.hostname in {"proceedings.neurips.cc","papers.nips.cc"} and landing.scheme=="https"
               and detail.get("url")==paper.get("url") and detail.get("status_code")==200
               and clean(attempt.get("requested_url") or attempt.get("url"))==clean(paper.get("pdf_url")))
    title,similarity,overlap=_best_full_text_title(paper,text)
    author_count=len(_author_family_tokens(paper.get("authors")))
    words,coverage,agreement=_front_abstract_agreement(paper,text)
    verified=bool(bound and similarity>=0.65 and author_count>=3 and overlap/author_count>=0.8
                  and words>=40 and coverage>=0.9 and agreement>=0.85)
    audit.update(accepted=verified,title_variant={"verified":verified,"canonical_proceedings_file_match":bound,
                 "pdf_title":title,"title_similarity":similarity,"author_family_overlap":overlap,
                 "abstract_token_coverage":coverage,"abstract_token_agreement":agreement})
    return verified,audit


def _same_virtual_poster(url,year,event_id):
    parsed=urlparse(url)
    return bool(parsed.scheme=="https" and parsed.hostname=="neurips.cc"
                and re.fullmatch(rf"/virtual/{int(year)}/(?:loc/[^/]+/)?poster/{re.escape(str(event_id))}/?",parsed.path))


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
    catalog_exhausted = payload.get("count") == len(results) and payload.get("next") is None
    if "count" in payload and not catalog_exhausted:
        raise IncompleteCatalogError(f"NeurIPS {year} presentation JSON is paginated or its count does not match")
    events = [
        event for event in results
        if isinstance(event, dict)
        and (
            re.fullmatch(
                rf"/virtual/{year}/(?:loc/[^/]+/)?poster/\d+/?",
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
    # This is a schedule, not a unique paper table. Repeated presentation
    # events must agree on paper identity; a journal-to-conference appearance
    # is not a newly accepted NeurIPS proceedings paper.
    journal_events = [event for event in events if clean(event.get("sourceurl")).startswith("journal-track/")]
    events = [event for event in events if not clean(event.get("sourceurl")).startswith("journal-track/")]
    groups = {}
    for event in events:
        groups.setdefault(clean(event.get("id")), []).append(event)
    unique = []
    author_resolutions = []
    for event_id, copies in groups.items():
        first = copies[0]
        for other in copies[1:]:
            if any(clean(first.get(key)) != clean(other.get(key)) for key in ("name", "sourceurl", "paper_url", "decision")) or _presentation_type(first) != _presentation_type(other):
                raise IncompleteCatalogError(f"NeurIPS duplicate event identity conflicts: {event_id}")
        if len({_author_key(_event_authors(event)) for event in copies}) > 1:
            detail = response(urljoin("https://neurips.cc", first["virtualsite_url"]), timeout=45)
            if not _same_virtual_poster(detail.url,year,event_id):
                raise IncompleteCatalogError(f"NeurIPS duplicate detail redirected: {event_id}")
            soup = BeautifulSoup(detail.text, "html.parser")
            authors = None
            for script in soup.select('script[type="application/ld+json"]'):
                try:
                    data = json.loads(script.string or script.get_text())
                except ValueError:
                    continue
                if isinstance(data, dict) and _title_key(data.get("name")) == _title_key(first.get("name")):
                    authors = [clean(a.get("name")) for a in data.get("author", []) if isinstance(a, dict)]
            matches = [event for event in copies if authors and _author_key(_event_authors(event)) == _author_key(authors)]
            if not matches:
                raise IncompleteCatalogError(f"NeurIPS duplicate authors remain unresolved: {event_id}")
            first = matches[0]
            author_resolutions.append({"id": event_id, "source": detail.url, "basis": "official_detail_jsonld_title_and_authors"})
        unique.append(first)
    duplicate_count = len(events) - len(unique)
    events = unique
    event_ids = [clean(event.get("id")) for event in events]
    invalid = [
        clean(event.get("name")) or clean(event.get("id"))
        for event in events
        if not clean(event.get("id"))
        or not clean(event.get("name"))
        or bool(re.fullmatch(r"\S+@\S+\.\S+", clean(event.get("name"))))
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
    event_receipt.update({"catalog_exhausted": catalog_exhausted, "source_event_count": len(results),
                         "excluded_nonposter_event_count": len(results) - len(events) - duplicate_count - len(journal_events),
                         "duplicate_presentation_count": duplicate_count, "duplicate_author_resolutions": author_resolutions,
                         "excluded_journal_presentation_count": len(journal_events),
                         "excluded_journal_paper_count": len({str(event.get('id')) for event in journal_events}),
                         "excluded_journal_source_groups": sorted({event['sourceurl'] for event in journal_events})})
    return events, event_receipt


def _openreview_note_id(url: Any) -> str:
    parsed = urlparse(clean(url))
    if parsed.hostname != "openreview.net" or parsed.path not in {"/forum", "/pdf"}:
        return ""
    value = (parse_qs(parsed.query).get("id") or [""])[0]
    return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else ""


def _virtual_detail(row):
    r = response(row["url"], timeout=45)
    year, event_id = row["year"], row["metadata"]["neurips_event_id"]
    if not _same_virtual_poster(r.url,year,event_id):
        raise IncompleteCatalogError("NeurIPS virtual detail redirected to a different event/year")
    soup = BeautifulSoup(r.text, "html.parser")
    text = soup.get_text("\n", strip=True)
    if _title_key(row["title"]) not in _title_key(text):
        raise IncompleteCatalogError("NeurIPS virtual detail title does not match the catalog")
    row["abstract"] = _extract_between_markers(text, "\nAbstract\n", ["\nShow more", "\nChat is not available", "\nSuccessful Page Load"])
    note_ids = {_openreview_note_id(a.get("href")) for a in soup.select('a[href]')} - {""}
    expected = clean(row["identifiers"].get("openreview_id"))
    if expected and note_ids and expected not in note_ids:
        raise IncompleteCatalogError("NeurIPS virtual detail OpenReview identity conflicts with the catalog")
    if not expected and len(note_ids) == 1:
        expected = next(iter(note_ids))
        row["identifiers"]["openreview_id"] = expected
    if expected:
        row["pdf_url"] = f"https://openreview.net/pdf?id={expected}"
    row["metadata"]["detail_receipt"] = receipt(r)


def _virtual_metadata(spec):
    year = int(spec["years"][0])
    events, catalog_receipt = _official_poster_events(year)
    if not catalog_receipt["catalog_exhausted"]:
        raise IncompleteCatalogError("NeurIPS pre-proceedings catalog lacks a complete count/next proof")
    rows = []
    for event in events:
        source_url = clean(event.get("sourceurl"))
        group = (parse_qs(urlparse(source_url).query).get("id") or [""])[0]
        if not re.fullmatch(rf"NeurIPS\.cc/{year}/[^/]+", group):
            raise IncompleteCatalogError(f"NeurIPS {year} poster has no unambiguous official research track: {event['id']}")
        note_id = _openreview_note_id(event.get("paper_url"))
        event_id = clean(event["id"])
        row = {"title": clean(event["name"]), "authors": _event_authors(event), "abstract": clean(event.get("abstract")), "year": year, "published": "", "venue": "NeurIPS", "url": urljoin("https://neurips.cc", event["virtualsite_url"]), "pdf_url": f"https://openreview.net/pdf?id={note_id}" if note_id else "", "categories": [], "identifiers": {"openreview_id": note_id}, "metadata": {"neurips_event_id": event_id, "neurips_event_source_url": source_url, "publication_status": "accepted", "metadata_source": "official_virtual_catalog"}}
        set_track(row, _event_track(event), source="neurips_official_event_source_group")
        set_presentation_type(row, _presentation_type(event), source=_presentation_source(event))
        rows.append(row)
    checkpointed_details(spec, rows, adapter="neurips_official_virtual", enrich=_virtual_detail, workers=worker_count(spec, 8))
    rows, proof = finish(spec, rows, adapter="neurips_official_virtual", requests=[catalog_receipt], proof="official_virtual_poster_catalog_count_reconciled_and_all_details_enriched", discovered_count=len(events))
    proof.update({"corpus_kind": "accepted_virtual_catalog", "coverage_scope": "snapshot", "snapshot_as_of": datetime.now(timezone.utc).isoformat(), "proceedings_published": False})
    return rows, proof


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



def _proceedings_soup(first, year):
    """Follow the same-year volume links; a landing page can show only one book."""
    pages=[first];seen={first.url.rstrip("/")};parts=[];proofs=[]
    for page in pages:
        soup=BeautifulSoup(page.text,"html.parser")
        paper_links=set()
        for anchor in soup.find_all("a",href=True):
            absolute=urljoin(page.url,anchor["href"])
            parsed=urlparse(absolute)
            if "-Abstract-" in parsed.path and parsed.path.endswith(".html"):
                paper_links.add(absolute);anchor["data-index-source"]=page.url
            anchor["href"]=absolute
            if parsed.hostname not in {"proceedings.neurips.cc","papers.nips.cc","papers.neurips.cc"}:continue
            if not re.fullmatch(rf"/(?:paper_files/paper|papers|paper)/{year}/vol[^/]+/?",parsed.path):continue
            key=absolute.rstrip("/")
            if key in seen:continue
            if len(seen)>=12:raise IncompleteCatalogError("Too many NeurIPS proceedings volumes to certify exhaustion")
            seen.add(key);extra=get(absolute,timeout=90);extra.raise_for_status();pages.append(extra)
        declared=re.search(r"\b([0-9,]+)\s+papers\b",soup.get_text(" ",strip=True),re.I)
        count=int(declared.group(1).replace(",","")) if declared else None
        if count is not None and len(paper_links)!=count:
            raise IncompleteCatalogError(f"NeurIPS {year} book count mismatch: declared={count}, links={len(paper_links)}")
        proofs.append({**receipt(page),"declared_count":count,"observed_paper_links":len(paper_links)})
        parts.append(str(soup))
    return BeautifulSoup("\n".join(parts),"html.parser"),proofs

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
        try:
            rows, proof = _virtual_metadata(spec)
            proof["proceedings_published"] = False if not_found == 2 else None
            return rows, proof
        except Exception as exc:
            if not_found == 2 and getattr(getattr(exc, "response", None), "status_code", None) == 404:
                raise AuthoritativeEmptyCatalog(f"NeurIPS has no published proceedings or virtual catalog for {year}") from exc
            raise
    soup, proceedings_receipts = _proceedings_soup(list_response, year)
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
        row = {"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": detail_url, "pdf_url": "", "venue": "NeurIPS", "categories": [], "identifiers": {}, "metadata": {"official_index": anchor.get("data-index-source", list_response.url)}}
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
            if year == 2025 and row.get("track") == "Creative AI Track":
                # The official 2025 call explicitly states that these papers
                # enter proceedings and are presented as posters.
                set_presentation_type(row,"poster",source="https://neurips.cc/Conferences/2025/CallForCreativeAI")
                row["metadata"]["presentation_identity_match"]="official_creative_ai_track_policy"
                continue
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
        requests=[*proceedings_receipts, event_receipt],
        proof="official_neurips_proceedings_and_poster_event_catalogs_exhausted_and_all_details_enriched",
        discovered_count=len(discovered),
    )
    details["detail_parser"] = "taste_neurips_marker_parser"
    details["detail_workers"] = workers
    return result, details
def pdf_candidates(paper: dict[str, Any]):
    rows = explicit_pdf(paper, "neurips_official_pdf", SOURCE)
    for row in rows:
        if urlparse(row["url"]).hostname == "openreview.net":
            row["kind"] = "neurips_openreview_pdf"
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
    venue_tokens=("nips",), accepted_adapters=("neurips_official_papers", "neurips_official_virtual"),
)
