from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .base import Channel, FullTextCachePolicy, FullTextPolicy, MetadataPolicy
from .fulltext_common import arxiv_html_policy, owner_matcher
from .runtime import clean
from ..storage import DATA_ROOT, METADATA_CACHE_ROOT

ID = "arxiv"
SOURCE = "arXiv"
METADATA_SCHEMA = 4
FULLTEXT_SCHEMA = 4
REQUIRED_METADATA_FIELDS = (
    "title", "abstract", "authors", "published", "year", "venue", "url", "pdf_url",
    "categories", "identifiers.arxiv_id", "identifiers.arxiv_versioned_id",
)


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
        policy=clean(spec.get("_cache_policy") or "reuse"),
        max_age_days=float(spec.get("_metadata_cache_max_age_days") or 7),
    )


def pdf_candidates(paper: dict[str, Any]) -> list[dict[str, str]]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    versioned = clean(identifiers.get("arxiv_versioned_id"))
    canonical = clean(identifiers.get("arxiv_id"))
    values = [versioned, canonical]
    return [
        {"url": f"https://arxiv.org/pdf/{value}", "kind": "arxiv_official_pdf", "official_source": SOURCE}
        for value in dict.fromkeys(item for item in values if item)
    ]


def cache_identity(paper: dict[str, Any]) -> dict[str, str]:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    value = clean(identifiers.get("arxiv_versioned_id")).lower()
    if not value:
        raise ValueError("arXiv full-text cache identity requires arxiv_versioned_id")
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


def upgrade_legacy_row(row: dict[str, Any]) -> dict[str, Any]:
    identifiers = row.get("identifiers") if isinstance(row.get("identifiers"), dict) else {}
    entry_url = clean(row.get("url"))
    versioned = entry_url.split("/abs/", 1)[-1].rstrip("/") if "/abs/" in entry_url else clean(identifiers.get("arxiv_id"))
    return {**row, "identifiers": {**identifiers, "arxiv_versioned_id": versioned}}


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
        legacy_row_upgrader=upgrade_legacy_row,
        legacy_schemas=(2, 3),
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
        legacy_schemas=(),
        identity_builder=cache_identity,
        alias_builder=cache_aliases,
        matcher=cache_matches,
    ),
)
