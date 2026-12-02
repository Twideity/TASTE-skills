from __future__ import annotations

import re
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from .anthology import ACL_CATALOG_PROOF, XML_ROOT, fetch_collections
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identifier, identity_validator
from .registration import conference_channel
from .runtime import clean
from .shared import explicit_pdf
from ..http import get

ID = "acl"
SOURCE = "ACL Anthology"
FULLTEXT_IDENTIFIERS = ("acl_anthology_id", "doi")
FULLTEXT_HOSTS = ("aclanthology.org",)
_PAPER_ID = r"\d{4}\.(?:acl-[a-z0-9-]+|findings-acl)\.\d+"
_PAPER_URL = rf"https?://aclanthology\.org/({_PAPER_ID})(v[1-9]\d*)?"
FULLTEXT_URL_PATTERNS = (rf"^{_PAPER_URL}\.pdf(?:[?#].*)?$",)
FULLTEXT_OFFICIAL_KINDS = ("acl_anthology_pdf",)
REQUIRED_METADATA_FIELDS = (*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES = (
    "metadata_pdf", "openalex_doi", "unpaywall_doi",
    "semantic_scholar_title", "hal_title", "arxiv_title",
)
FULLTEXT_IDENTITY_VALIDATOR = identity_validator(
    ID, identifiers=FULLTEXT_IDENTIFIERS, official_hosts=FULLTEXT_HOSTS,
    official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    official_url_patterns=FULLTEXT_URL_PATTERNS,
    required_official_identifiers=("acl_anthology_id",),
    fallback_routes=FULLTEXT_FALLBACK_ROUTES,
)


def _volume_track(volume_id: str) -> str:
    token = clean(volume_id).lower()
    return {
        "long papers": "Long Papers",
        "long": "Long Papers",
        "short papers": "Short Papers",
        "short": "Short Papers",
        "demo papers": "System Demonstrations",
        "demo": "System Demonstrations",
        "demos": "System Demonstrations",
        "srw papers": "Student Research Workshop",
        "srw": "Student Research Workshop",
        "tutorials": "Tutorials",
        "industry papers": "Industry Track",
        "industry": "Industry Track",
    }.get(token, clean(volume_id).replace("_", " ").title())


def fetch_metadata(spec):
    return fetch_collections(spec, ID, _volume_track, get)


def _catalog_coverage(payload, spec):
    year = int(spec["years"][0])
    proof = payload.get("receipt") or {}
    requests = proof.get("requests") or []
    if proof.get("exhaustion_proof") != ACL_CATALOG_PROOF or not isinstance(requests, list) or len(requests) != 2:
        return False, {"reason": "missing_anthology_collection_receipts"}
    counts = Counter()
    for name, request in zip(("acl", "findings"), requests):
        collection = f"{year}.{name}"
        if not isinstance(request, dict) or request.get("collection") != collection or request.get("url") != f"{XML_ROOT}/{collection}.xml":
            return False, {"reason": "unexpected_anthology_collection_receipt"}
        volumes = request.get("volumes")
        if not isinstance(volumes, dict) or any(type(count) is not int or count <= 0 for count in volumes.values()):
            return False, {"reason": "invalid_anthology_volume_counts"}
        if name == "findings" and request.get("status_code") == 404 and not volumes:
            continue
        if request.get("status_code") != 200 or (name == "acl" and not volumes) or (name == "findings" and set(volumes) - {"acl"}):
            return False, {"reason": "unverified_anthology_collection_scope"}
        counts.update({f"{collection}-{volume}": count for volume, count in volumes.items()})
    actual = Counter(
        identifier(row, "acl_anthology_id").rpartition(".")[0]
        for row in payload.get("papers", []) if isinstance(row, dict)
    )
    return actual == counts, {"anthology_volume_counts_match": actual == counts}


def pdf_candidates(paper: dict[str, Any]):
    rows = explicit_pdf(paper, "acl_anthology_pdf", SOURCE)
    anthology_id = identifier(paper, "acl_anthology_id")
    for row in rows:
        match = re.fullmatch(FULLTEXT_URL_PATTERNS[0], row["url"])
        if match and (not anthology_id or match[1] == anthology_id):
            return rows
    location = clean(paper.get("url") or (paper.get("metadata") or {}).get("url"))
    page = re.fullmatch(_PAPER_URL + r"/?", location)
    if page and (not anthology_id or anthology_id == page[1]):
        anthology_id = page[1] + (page[2] or "")
    if re.fullmatch(_PAPER_ID + r"(?:v[1-9]\d*)?", anthology_id):
        rows.append({"url": f"https://aclanthology.org/{anthology_id}.pdf", "kind": "acl_anthology_pdf", "official_source": SOURCE})
    return rows


def validate_fulltext_identity(paper, text, attempt, baseline_ok):
    accepted, audit = FULLTEXT_IDENTITY_VALIDATOR(paper, text, attempt, baseline_ok)
    expected = identifier(paper, "acl_anthology_id")
    version = ""
    for url in (paper.get("pdf_url"), (paper.get("metadata") or {}).get("pdf_url")):
        pinned = re.fullmatch(FULLTEXT_URL_PATTERNS[0], clean(url))
        if pinned and pinned[1] == expected and pinned[2]:
            version = pinned[2]
    for field in ("requested_url", "url"):
        url = clean(attempt.get(field))
        if not url:
            continue
        observed = re.fullmatch(FULLTEXT_URL_PATTERNS[0], url)
        official = attempt.get("kind") in FULLTEXT_OFFICIAL_KINDS
        if (official or urlsplit(url).hostname == "aclanthology.org") and (
            not observed or not expected or observed[1] != expected or (version and observed[2] != version)
        ):
            audit.setdefault("identifier_conflicts", {})["acl_anthology_locator"] = {
                "expected": expected + version, "observed": url, "field": field,
            }
            audit["accepted"] = False
            return False, audit
        if observed and observed[2]:
            version = observed[2]
    return accepted, audit


CHANNEL = conference_channel(
    channel_id=ID, official_source=SOURCE, metadata_fetcher=fetch_metadata,
    metadata_schema=5, metadata_workers=8, pdf_workers=6, metadata_cache_extra_validator=_catalog_coverage,
    required_metadata_fields=REQUIRED_METADATA_FIELDS, pdf_builder=pdf_candidates,
    fulltext_identity_validator=validate_fulltext_identity,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,
    official_fulltext_hosts=FULLTEXT_HOSTS, fulltext_schema=4,
    official_fulltext_url_patterns=FULLTEXT_URL_PATTERNS,
    venue_tokens=("acl",),
    owner_hosts=("aclanthology.org",), owner_path_markers=(".acl-", ".findings-acl."),
)
