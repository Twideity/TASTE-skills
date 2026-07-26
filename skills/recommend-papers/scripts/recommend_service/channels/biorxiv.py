from __future__ import annotations

from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote, urlparse

from .base import Channel, FullTextCachePolicy, FullTextPolicy, MetadataPolicy
from .fulltext_common import article_html_policy, owner_matcher
from .runtime import clean
from ..storage import DATA_ROOT, METADATA_CACHE_ROOT

ID = "biorxiv"
SOURCE = "bioRxiv"
METADATA_SCHEMA = 3
FULLTEXT_SCHEMA = 4
REQUIRED_METADATA_FIELDS = (
    "title", "abstract", "authors", "published", "year", "venue", "url", "pdf_url",
    "identifiers.doi", "identifiers.biorxiv_version",
)


def day_cache_path(day: str) -> Path:
    return METADATA_CACHE_ROOT / ID / f"{day}.json"


def page_stage_path(start_date: str, end_date: str, cursor: int) -> Path:
    return DATA_ROOT / "state" / f"{ID}-staging" / f"{start_date}_{end_date}" / f"{cursor:06d}.json"


def fetch_metadata(spec: dict[str, Any]):
    from ..metadata import fetch_biorxiv_cached

    return fetch_biorxiv_cached(
        spec,
        policy=clean(spec.get("_cache_policy") or "reuse"),
        max_age_days=float(spec.get("_metadata_cache_max_age_days") or 7),
    )


def pdf_candidates(paper: dict[str, Any]) -> list[dict[str, str]]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    doi = clean(identifiers.get("doi"))
    version = clean(identifiers.get("biorxiv_version"))
    return [{
        "url": f"https://www.biorxiv.org/content/{doi}v{version}.full.pdf",
        "kind": "biorxiv_official_pdf",
        "official_source": SOURCE,
    }] if doi and version else []


def cache_identity(paper: dict[str, Any]) -> dict[str, str]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    doi = clean(identifiers.get("doi")).lower()
    version = clean(identifiers.get("biorxiv_version"))
    if not doi or not version:
        raise ValueError("bioRxiv full-text cache identity requires DOI and version")
    return {"channel": ID, "doi_version": f"{doi}v{version}"}


def cache_aliases(paper: dict[str, Any]) -> list[str]:
    identity = cache_identity(paper)["doi_version"]
    aliases = [f"channel:{ID}|doi_version:{identity}"]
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
    expected = cache_identity(paper)["doi_version"]
    kind = clean(attempt.get("kind"))
    kind_match = kind in {"biorxiv_official_pdf", "biorxiv_official_html"}
    exact_version_match = False
    locator_pattern = re.compile(
        re.escape(f"/content/{expected}") + r"(?:[./]|$)",
        re.IGNORECASE,
    )
    for name in ("requested_url", "url"):
        parsed = urlparse(unquote(clean(attempt.get(name))))
        host = parsed.netloc.lower()
        if host != "biorxiv.org" and not host.endswith(".biorxiv.org"):
            continue
        if locator_pattern.search(parsed.path):
            exact_version_match = True
            break
    accepted = bool(baseline_ok and kind_match and exact_version_match)
    return accepted, {
        "channel": ID,
        "baseline_title_author_ok": bool(baseline_ok),
        "official_candidate_kind_match": kind_match,
        "required_doi_version": expected,
        "exact_official_versioned_locator_match": exact_version_match,
        "accepted": accepted,
    }


def cache_matches(paper: dict[str, Any], cached_paper: dict[str, Any]) -> bool:
    return cache_identity(paper) == cache_identity(cached_paper)


def validate_day_cache(payload: dict[str, Any], spec: dict[str, Any]):
    papers = payload.get("papers") if isinstance(payload, dict) and isinstance(payload.get("papers"), list) else []
    day = clean(spec.get("day"))
    identities = []
    invalid = []
    for row in papers:
        identifiers = row.get("identifiers") if isinstance(row, dict) and isinstance(row.get("identifiers"), dict) else {}
        doi = clean(identifiers.get("doi")).lower()
        version = clean(identifiers.get("biorxiv_version"))
        identity = f"{doi}v{version}" if doi and version else ""
        identities.append(identity)
        if not identity or clean(row.get("published"))[:10] != day:
            invalid.append(clean(row.get("title")) or "<invalid-row>")
    try:
        server_total_ok = int(payload.get("server_total") or 0) == len(papers)
    except (TypeError, ValueError):
        server_total_ok = False
    complete = bool(
        isinstance(payload, dict)
        and payload.get("schema_version") == METADATA_SCHEMA
        and clean(payload.get("source")).lower() == ID
        and clean(payload.get("date")) == day
        and payload.get("exhausted") is True
        and payload.get("truncated") is False
        and bool(payload.get("exhaustion_proof"))
        and server_total_ok
        and not invalid
        and len(identities) == len(set(identities))
    )
    return complete, {"invalid_records": invalid[:5], "duplicate_count": len(identities)-len(set(identities)), "server_total_ok": server_total_ok}


def upgrade_legacy_row(row: dict[str, Any]) -> dict[str, Any]:
    authors = row.get("authors")
    if isinstance(authors, list):
        normalized = [clean(item) for item in authors if clean(item)]
    else:
        normalized = [clean(item) for item in re.split(r"\s*;\s*", clean(authors)) if clean(item)]
    return {**row, "authors": normalized}


CHANNEL = Channel(
    id=ID,
    kind=ID,
    official_source=SOURCE,
    paper_matcher=owner_matcher(ID, hosts=("biorxiv.org",), venue_tokens=("biorxiv",)),
    metadata=MetadataPolicy(
        fetcher=fetch_metadata,
        schema=METADATA_SCHEMA,
        workers=1,
        cache_validator=validate_day_cache,
        cache_path=None,
        required_fields=REQUIRED_METADATA_FIELDS,
        legacy_row_upgrader=upgrade_legacy_row,
        legacy_schemas=(2,),
        partition_cache_path=day_cache_path,
        stage_path=page_stage_path,
    ),
    fulltext=FullTextPolicy(
        workers=2,
        candidates=pdf_candidates,
        identity_validator=validate_fulltext_identity,
        html_policy=article_html_policy,
        official_candidate_kinds=("biorxiv_official_pdf", "biorxiv_official_html"),
        fallback_routes=(),
        allow_pmc_xml=False,
    ),
    fulltext_cache=FullTextCachePolicy(
        schema=FULLTEXT_SCHEMA,
        legacy_schemas=(),
        identity_builder=cache_identity,
        alias_builder=cache_aliases,
        matcher=cache_matches,
    ),
)
