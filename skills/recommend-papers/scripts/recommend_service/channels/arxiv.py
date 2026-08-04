from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .base import Channel, FullTextCachePolicy, FullTextPolicy, MetadataPolicy
from .fulltext_common import arxiv_html_policy, owner_matcher
from .runtime import clean
from ..http import bounded_request_policy, cooldown_remaining, get, receipt
from ..storage import DATA_ROOT, METADATA_CACHE_ROOT
from ..defaults import CACHE_POLICY, METADATA_CACHE_MAX_AGE_DAYS

ID = "arxiv"
SOURCE = "arXiv"
METADATA_SCHEMA = 4
FULLTEXT_SCHEMA = 4
REQUIRED_METADATA_FIELDS = (
    "title", "abstract", "authors", "published", "year", "venue", "url", "pdf_url",
    "categories", "identifiers.arxiv_id", "identifiers.arxiv_versioned_id",
)
ARXIV_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
_VERSIONED_ID_RE = re.compile(
    r"^(?:\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})v\d+$",
    re.IGNORECASE,
)


def _versioned_id(value: Any) -> str:
    text = unquote(clean(value)).strip().rstrip("/")
    if "/abs/" in text:
        text = text.split("/abs/", 1)[1]
    elif "/pdf/" in text:
        text = text.split("/pdf/", 1)[1]
    text = text.removesuffix(".pdf")
    return text if _VERSIONED_ID_RE.fullmatch(text) else ""


def parse_atom_entries(root: ET.Element) -> list[dict[str, Any]]:
    """Parse official Atom entries into the arXiv channel's canonical shape."""
    rows = []
    for entry in root.findall("atom:entry", ARXIV_NS):
        entry_url = clean(entry.findtext("atom:id", default="", namespaces=ARXIV_NS))
        versioned_id = _versioned_id(entry_url)
        if not versioned_id:
            continue
        arxiv_id = re.sub(r"v\d+$", "", versioned_id, flags=re.IGNORECASE)
        rows.append({
            "title": clean(entry.findtext("atom:title", default="", namespaces=ARXIV_NS)),
            "abstract": clean(entry.findtext("atom:summary", default="", namespaces=ARXIV_NS)),
            "authors": [
                clean(author.findtext("atom:name", default="", namespaces=ARXIV_NS))
                for author in entry.findall("atom:author", ARXIV_NS)
                if clean(author.findtext("atom:name", default="", namespaces=ARXIV_NS))
            ],
            "published": clean(entry.findtext("atom:published", default="", namespaces=ARXIV_NS)),
            "url": f"https://arxiv.org/abs/{versioned_id}",
            "pdf_url": f"https://arxiv.org/pdf/{versioned_id}",
            "venue": SOURCE,
            "categories": [
                clean(item.attrib.get("term"))
                for item in entry.findall("atom:category", ARXIV_NS)
                if clean(item.attrib.get("term"))
            ],
            "identifiers": {
                "arxiv_id": arxiv_id,
                "arxiv_versioned_id": versioned_id,
                "doi": clean(entry.findtext("arxiv:doi", default="", namespaces=ARXIV_NS)),
            },
        })
    return rows


def _title_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean(value).lower())


def _author_families(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set().union(*(_author_families(item) for item in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_author_families(item) for item in value)) if value else set()
    parts = re.findall(r"[A-Za-z][A-Za-z'-]+", clean(value).lower())
    return {parts[-1]} if parts else set()


def _doi(value: Any) -> str:
    return clean(value).lower().removeprefix("https://doi.org/").removeprefix("http://doi.org/")


def _abstract_tokens(value: Any) -> set[str]:
    return {
        token.lower()
        for token in re.findall(r"[A-Za-z0-9]+", clean(value))
        if len(token) >= 3
    }


def _quoted_query(value: Any) -> str:
    return re.sub(r'["\\]+', " ", clean(value))


def _title_search_query(paper: dict[str, Any]) -> str:
    title = clean(paper.get("title"))
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    doi = _doi(identifiers.get("doi") or paper.get("doi"))
    authors = paper.get("authors") if isinstance(paper.get("authors"), list) else []
    authors = [_quoted_query(author) for author in authors if _quoted_query(author)]
    clauses = [f'ti:"{_quoted_query(title)}"']
    if doi:
        clauses.append(f'all:"{_quoted_query(doi)}"')
    anchor = clean(title.split(":", 1)[0]) if ":" in title else ""
    if anchor and len(anchor) <= 48 and authors:
        clauses.append(f'(all:"{_quoted_query(anchor)}" AND au:"{authors[0]}")')
    if len(authors) >= 2:
        clauses.append(f'(au:"{authors[0]}" AND au:"{authors[1]}")')
    return " OR ".join(dict.fromkeys(clauses))


def _title_search_queries(paper: dict[str, Any]) -> list[tuple[str, str]]:
    title = clean(paper.get("title"))
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    doi = _doi(identifiers.get("doi") or paper.get("doi"))
    strict = [f'ti:"{_quoted_query(title)}"']
    if doi:
        strict.append(f'all:"{_quoted_query(doi)}"')
    queries = [("exact_title_or_doi", " OR ".join(strict))]
    expanded = _title_search_query(paper)
    if expanded != queries[0][1]:
        queries.append(("title_doi_anchor_authors", expanded))
    return queries


def _candidate_identity_evidence(
    paper: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    expected_ids = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    observed_ids = candidate.get("identifiers") if isinstance(candidate.get("identifiers"), dict) else {}
    expected_doi = _doi(expected_ids.get("doi") or paper.get("doi"))
    observed_doi = _doi(observed_ids.get("doi"))
    doi_match = bool(expected_doi and observed_doi == expected_doi)
    doi_conflict = bool(expected_doi and observed_doi and not doi_match)
    title_match = _title_key(candidate.get("title")) == _title_key(paper.get("title"))
    expected_authors = _author_families(paper.get("authors"))
    observed_authors = _author_families(candidate.get("authors"))
    author_overlap = len(expected_authors & observed_authors)
    author_coverage = author_overlap / max(1, len(expected_authors))
    expected_abstract = _abstract_tokens(paper.get("abstract"))
    observed_abstract = _abstract_tokens(candidate.get("abstract"))
    abstract_coverage = len(expected_abstract & observed_abstract) / max(1, len(expected_abstract))
    author_identity = bool(
        not expected_authors
        or author_overlap >= 1
    )
    abstract_author_identity = bool(
        len(expected_abstract) >= 40
        and abstract_coverage >= 0.8
        and author_overlap >= 2
        and author_coverage >= 0.6
    )
    accepted = bool(
        not doi_conflict
        and (
            (doi_match and author_identity)
            or (title_match and author_identity)
            or abstract_author_identity
        )
    )
    match = (
        "exact_doi" if doi_match and author_identity
        else "exact_title_authors" if title_match and author_identity
        else "abstract_authors" if abstract_author_identity
        else "none"
    )
    return {
        "accepted": accepted,
        "match": match,
        "doi_match": doi_match,
        "doi_conflict": doi_conflict,
        "title_match": title_match,
        "author_family_overlap": author_overlap,
        "author_family_coverage": round(author_coverage, 4),
        "abstract_token_coverage": round(abstract_coverage, 4),
    }


def _best_candidate(
    paper: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ranked = []
    for candidate in candidates:
        evidence = _candidate_identity_evidence(paper, candidate)
        if evidence["accepted"]:
            rank = {"exact_doi": 3, "exact_title_authors": 2, "abstract_authors": 1}[evidence["match"]]
            ranked.append((rank, evidence, candidate))
    if not ranked:
        return None, None
    _rank, evidence, candidate = max(
        ranked,
        key=lambda item: (
            item[0],
            item[1]["abstract_token_coverage"],
            item[1]["author_family_coverage"],
        ),
    )
    return candidate, evidence


def exact_title_matches(
    papers: list[dict[str, Any]],
) -> list[tuple[dict[str, Any] | None, dict[str, Any]]]:
    """Resolve exact-title conference matches in bounded official API batches."""
    results: list[tuple[dict[str, Any] | None, dict[str, Any]]] = [
        (None, {"kind": "arxiv_title_lookup", "status": "skipped_missing_title"})
        for _paper in papers
    ]
    pending = [
        (index, paper, f'ti:"{_quoted_query(paper.get("title"))}"')
        for index, paper in enumerate(papers)
        if clean(paper.get("title"))
    ]
    batches: list[list[tuple[int, dict[str, Any], str]]] = []
    for item in pending:
        if not batches or len(batches[-1]) >= 10 or sum(len(row[2]) for row in batches[-1]) + len(item[2]) > 3000:
            batches.append([])
        batches[-1].append(item)
    for batch in batches:
        remaining = cooldown_remaining("arxiv")
        if remaining > 75:
            for index, _paper, _query in batch:
                results[index] = (None, {
                    "kind": "arxiv_title_lookup",
                    "status": "skipped_cooldown",
                    "strategy": "batched_exact_titles",
                    "cooldown_remaining_seconds": round(remaining, 3),
                })
            continue
        search_query = " OR ".join(item[2] for item in batch)
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=75.0, wall_timeout_seconds=120.0):
                response = get(
                    "https://export.arxiv.org/api/query",
                    params={
                        "search_query": search_query,
                        "start": 0,
                        "max_results": min(100, len(batch) * 6),
                        "sortBy": "relevance",
                        "sortOrder": "descending",
                    },
                    timeout=45,
                )
            batch_receipt = {
                "kind": "arxiv_title_lookup",
                "strategy": "batched_exact_titles",
                "batch_size": len(batch),
                **receipt(response),
            }
            candidates = parse_atom_entries(ET.fromstring(response.content)) if response.ok else []
            batch_receipt["candidate_count"] = len(candidates)
            for index, paper, _query in batch:
                candidate, evidence = _best_candidate(paper, candidates)
                lookup = dict(batch_receipt)
                if candidate is None or evidence is None:
                    lookup["match"] = "none"
                    results[index] = (None, lookup)
                    continue
                observed_ids = candidate.get("identifiers") if isinstance(candidate.get("identifiers"), dict) else {}
                lookup.update({
                    **{key: value for key, value in evidence.items() if key != "accepted"},
                    "identity_matched": True,
                    "arxiv_versioned_id": clean(observed_ids.get("arxiv_versioned_id")),
                })
                results[index] = (candidate, lookup)
        except Exception as exc:
            for index, _paper, _query in batch:
                results[index] = (None, {
                    "kind": "arxiv_title_lookup",
                    "status": "error",
                    "strategy": "batched_exact_titles",
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:500],
                })
    return results


def exact_title_match(paper: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Resolve a conference paper to one strongly identified versioned arXiv row."""
    title = clean(paper.get("title"))
    lookup: dict[str, Any] = {"kind": "arxiv_title_lookup"}
    if not title:
        return None, {**lookup, "status": "skipped_missing_title"}
    remaining = cooldown_remaining("arxiv")
    if remaining > 0:
        return None, {
            **lookup,
            "status": "skipped_cooldown",
            "cooldown_remaining_seconds": round(remaining, 3),
        }
    try:
        query_attempts = []
        for strategy, search_query in _title_search_queries(paper):
            with bounded_request_policy(
                max_attempts=2,
                max_wait_seconds=75.0,
                wall_timeout_seconds=120.0,
            ):
                response = get(
                    "https://export.arxiv.org/api/query",
                    params={
                        "search_query": search_query,
                        "start": 0,
                        "max_results": 20,
                        "sortBy": "relevance",
                        "sortOrder": "descending",
                    },
                    timeout=45,
                )
            attempt = {"strategy": strategy, **receipt(response)}
            if not response.ok:
                query_attempts.append(attempt)
                continue
            candidates = parse_atom_entries(ET.fromstring(response.content))
            attempt["candidate_count"] = len(candidates)
            query_attempts.append(attempt)
            candidate, evidence = _best_candidate(paper, candidates)
            if candidate is None or evidence is None:
                continue
            observed_ids = candidate.get("identifiers") if isinstance(candidate.get("identifiers"), dict) else {}
            lookup.update({
                **attempt,
                **{key: value for key, value in evidence.items() if key != "accepted"},
                "query_attempts": query_attempts,
                "identity_matched": True,
                "arxiv_versioned_id": clean(observed_ids.get("arxiv_versioned_id")),
            })
            return candidate, lookup
        lookup["query_attempts"] = query_attempts
        if query_attempts:
            lookup.update(query_attempts[-1])
        lookup["match"] = "none"
        return None, lookup
    except Exception as exc:
        return None, {
            **lookup,
            "status": "error",
            "error_type": type(exc).__name__,
            "message": str(exc)[:500],
        }


def exact_title_pdf_candidates(
    paper: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Delegate a conference's allowed arXiv fallback to this channel."""
    matched, lookup = exact_title_match(paper)
    if matched is None:
        return [], [lookup]
    identifiers = matched.get("identifiers") if isinstance(matched.get("identifiers"), dict) else {}
    evidence = {
        "type": "arxiv_identity",
        "match": clean(lookup.get("match")),
        "title": clean(matched.get("title")),
        "authors": matched.get("authors") if isinstance(matched.get("authors"), list) else [],
        "doi": _doi(identifiers.get("doi")),
        "arxiv_id": clean(identifiers.get("arxiv_id")),
        "arxiv_versioned_id": clean(identifiers.get("arxiv_versioned_id")),
        "author_family_overlap": lookup.get("author_family_overlap"),
        "author_family_coverage": lookup.get("author_family_coverage"),
        "abstract_token_coverage": lookup.get("abstract_token_coverage"),
    }
    candidates = []
    for candidate in CHANNEL.pdf_candidates(matched):
        candidates.append({
            **candidate,
            "kind": "arxiv_exact_title_pdf",
            "arxiv_candidate_kind": candidate["kind"],
            "delegated_channel": ID,
            "identity_evidence": evidence,
        })
    return candidates, [lookup]


def day_cache_path(category: str, day: str) -> Path:
    safe_category = re.sub(r"[^A-Za-z0-9._-]+", "_", category)
    return METADATA_CACHE_ROOT / ID / safe_category / f"{day}.json"


def page_stage_path(category: str, start_date: str, end_date: str, offset: int) -> Path:
    safe_category = re.sub(r"[^A-Za-z0-9._-]+", "_", category)
    return DATA_ROOT / "state" / f"{ID}-staging" / safe_category / f"{start_date}_{end_date}" / f"{offset:06d}.json"


def fetch_metadata(spec: dict[str, Any]):
    from ..metadata import fetch_arxiv_cached

    return fetch_arxiv_cached(
        spec,
        policy=clean(spec.get("_cache_policy") or CACHE_POLICY),
        max_age_days=float(spec.get("_metadata_cache_max_age_days") or METADATA_CACHE_MAX_AGE_DAYS),
    )


def official_pdf_candidate(value: Any) -> dict[str, str] | None:
    versioned = _versioned_id(value)
    if not versioned:
        return None
    return {
        "url": f"https://arxiv.org/pdf/{versioned}",
        "kind": "arxiv_official_pdf",
        "official_source": SOURCE,
    }


def pdf_candidates(paper: dict[str, Any]) -> list[dict[str, str]]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    candidate = official_pdf_candidate(identifiers.get("arxiv_versioned_id"))
    return [candidate] if candidate is not None else []


def cache_identity(paper: dict[str, Any]) -> dict[str, str]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    value = _versioned_id(identifiers.get("arxiv_versioned_id")).lower()
    if not value:
        raise ValueError("arXiv full-text cache identity requires a versioned arxiv_versioned_id")
    return {"channel": ID, "arxiv_versioned_id": value}


def cache_aliases(paper: dict[str, Any]) -> list[str]:
    identity = cache_identity(paper)["arxiv_versioned_id"]
    aliases = [f"channel:{ID}|arxiv_versioned_id:{identity}"]
    for name in ("url", "pdf_url"):
        value = clean(paper.get(name))
        if value:
            aliases.append(f"channel:{ID}|{name}:{value}")
    return aliases


def validate_fulltext_identity(
    paper: dict[str, Any],
    text: str,
    attempt: dict[str, Any],
    baseline_ok: bool,
) -> tuple[bool, dict[str, Any]]:
    expected = cache_identity(paper)["arxiv_versioned_id"]
    kind_match = clean(attempt.get("kind")) == "arxiv_official_pdf"
    exact_version_match = False
    for name in ("requested_url", "url"):
        parsed = urlparse(unquote(clean(attempt.get(name))))
        host = parsed.netloc.lower()
        if host != "arxiv.org" and not host.endswith(".arxiv.org"):
            continue
        if "/pdf/" not in parsed.path:
            continue
        observed = parsed.path.split("/pdf/", 1)[1].removesuffix(".pdf").rstrip("/").lower()
        if observed == expected:
            exact_version_match = True
            break
    accepted = bool(baseline_ok and kind_match and exact_version_match)
    return accepted, {
        "channel": ID,
        "baseline_title_author_ok": bool(baseline_ok),
        "official_candidate_kind_match": kind_match,
        "required_arxiv_versioned_id": expected,
        "exact_official_pdf_locator_match": exact_version_match,
        "accepted": accepted,
    }


def cache_matches(paper: dict[str, Any], cached_paper: dict[str, Any]) -> bool:
    return cache_identity(paper) == cache_identity(cached_paper)


def validate_day_cache(payload: dict[str, Any], spec: dict[str, Any]):
    papers = payload.get("papers") if isinstance(payload, dict) and isinstance(payload.get("papers"), list) else []
    day = clean(spec.get("day"))
    category = clean(spec.get("category"))
    identities = []
    invalid = []
    for row in papers:
        identifiers = row.get("identifiers") if isinstance(row, dict) and isinstance(row.get("identifiers"), dict) else {}
        identity = clean(identifiers.get("arxiv_versioned_id")).lower()
        identities.append(identity)
        categories = row.get("categories") if isinstance(row, dict) and isinstance(row.get("categories"), list) else []
        if not identity or clean(row.get("published"))[:10] != day or category not in categories:
            invalid.append(clean(row.get("title")) or "<invalid-row>")
    complete = bool(
        isinstance(payload, dict)
        and payload.get("schema_version") == METADATA_SCHEMA
        and clean(payload.get("source")).lower() == ID
        and clean(payload.get("date")) == day
        and clean(payload.get("category")) == category
        and payload.get("exhausted") is True
        and payload.get("truncated") is False
        and bool(payload.get("range_exhaustion_proof"))
        and not invalid
        and len(identities) == len(set(identities))
    )
    return complete, {"invalid_records": invalid[:5], "duplicate_count": len(identities)-len(set(identities))}


CHANNEL = Channel(
    id=ID,
    kind=ID,
    official_source=SOURCE,
    paper_matcher=owner_matcher(ID, hosts=("arxiv.org",), venue_tokens=("arxiv",)),
    metadata=MetadataPolicy(
        fetcher=fetch_metadata,
        schema=METADATA_SCHEMA,
        workers=1,
        cache_validator=validate_day_cache,
        cache_path=None,
        required_fields=REQUIRED_METADATA_FIELDS,
        partition_cache_path=day_cache_path,
        stage_path=page_stage_path,
    ),
    fulltext=FullTextPolicy(
        workers=2,
        candidates=pdf_candidates,
        identity_validator=validate_fulltext_identity,
        html_policy=arxiv_html_policy,
        official_candidate_kinds=("arxiv_official_pdf",),
        fallback_routes=(),
        allow_pmc_xml=False,
    ),
    fulltext_cache=FullTextCachePolicy(
        schema=FULLTEXT_SCHEMA,
        identity_builder=cache_identity,
        alias_builder=cache_aliases,
        matcher=cache_matches,
    ),
)
