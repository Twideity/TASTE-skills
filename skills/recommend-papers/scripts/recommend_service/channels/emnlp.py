from __future__ import annotations

import re
from typing import Any

from .anthology import fetch_collections
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean
from .shared import explicit_pdf, values_blob
from ..http import get

ID = "emnlp"
SOURCE = "ACL Anthology"
FULLTEXT_IDENTIFIERS = ("acl_anthology_id", "doi")
FULLTEXT_HOSTS = ("aclanthology.org",)
FULLTEXT_URL_PATTERNS = (
    r"aclanthology\.org/\d{4}\.(?:emnlp-|findings-emnlp)",
)
FULLTEXT_OFFICIAL_KINDS = ("emnlp_anthology_pdf",)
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
        "main": "Main Conference",
        "demos": "System Demonstrations",
        "demo": "System Demonstrations",
        "industry": "Industry Track",
        "tutorials": "Tutorials",
    }.get(token, clean(volume_id).replace("_", " ").title())


def fetch_metadata(spec):
    return fetch_collections(spec, ID, _volume_track, get)


def pdf_candidates(paper: dict[str, Any]):
    rows = explicit_pdf(paper, "emnlp_anthology_pdf", SOURCE)
    for pid in re.findall(r"aclanthology\.org/([0-9]{4}\.[A-Za-z0-9-]+\.\d+)/?", values_blob(paper)):
        rows.append({"url": f"https://aclanthology.org/{pid}.pdf", "kind": "emnlp_anthology_pdf", "official_source": SOURCE})
    return list({row["url"]: row for row in rows}.values())


CHANNEL = conference_channel(
    channel_id=ID, official_source=SOURCE, metadata_fetcher=fetch_metadata,
    metadata_schema=4, metadata_workers=8, pdf_workers=6,
    required_metadata_fields=REQUIRED_METADATA_FIELDS, pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,
    official_fulltext_hosts=FULLTEXT_HOSTS, fulltext_schema=4,
    official_fulltext_url_patterns=FULLTEXT_URL_PATTERNS,
    venue_tokens=("emnlp",),
    owner_hosts=("aclanthology.org",),
    owner_path_markers=(".emnlp-", ".findings-emnlp"),
)
