from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

from bs4 import BeautifulSoup

from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, abstract_is_real, checkpointed_details, clean, finish, set_track, worker_count
from .shared import acl_pdf_abstract, explicit_pdf, values_blob
from ..http import get, receipt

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


def _volume_track(volume_id: str, *, findings: bool) -> str:
    if findings:
        return "Findings of EMNLP"
    token = clean(volume_id).lower()
    return {
        "main": "Main Conference",
        "demos": "System Demonstrations",
        "demo": "System Demonstrations",
        "industry": "Industry Track",
        "tutorials": "Tutorials",
    }.get(token, clean(volume_id).replace("_", " ").title())


def _detail(row: dict[str, Any]) -> None:
    response = get(str(row["url"]), timeout=45)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    node = soup.select_one("#abstract, .card-body.acl-abstract, div.acl-abstract")
    if node:
        row["abstract"] = re.sub(r"^abstract\s*[:—-]?\s*", "", clean(node.get_text(" ", strip=True)), flags=re.I)
    if not abstract_is_real(row.get("abstract")):
        acl_pdf_abstract(row)
    row.setdefault("metadata", {})["detail_receipt"] = receipt(response)


def fetch_metadata(spec):
    year = int(spec["years"][0])
    requests = []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    discovered_count = 0
    authoritative_absence_routes = 0
    for source_url, wanted_volume in (
        (f"https://raw.githubusercontent.com/acl-org/acl-anthology/master/data/xml/{year}.emnlp.xml", ""),
        (f"https://raw.githubusercontent.com/acl-org/acl-anthology/master/data/xml/{year}.findings.xml", "emnlp"),
    ):
        response = get(source_url, timeout=90)
        requests.append(receipt(response))
        if response.status_code == 404:
            authoritative_absence_routes += 1
            continue
        response.raise_for_status()
        root = ET.fromstring(response.content)
        matching_volumes = [
            volume for volume in root.findall("volume")
            if not wanted_volume or clean(volume.get("id")).lower() == wanted_volume
        ]
        if not matching_volumes or not any(volume.findall("paper") for volume in matching_volumes):
            authoritative_absence_routes += 1
            continue
        for volume in matching_volumes:
            is_findings=".findings.xml" in source_url
            for node in volume.findall("paper"):
                discovered_count += 1
                title_node = node.find("title")
                title = clean("".join(title_node.itertext()) if title_node is not None else "")
                if not title:
                    continue
                anthology_id = clean(node.findtext("url")) or f"{year}.emnlp-{volume.get('id')}.{node.get('id')}"
                paper_url = f"https://aclanthology.org/{anthology_id.strip('/')}/"
                if paper_url in seen:
                    continue
                seen.add(paper_url)
                authors = []
                for author in node.findall("author"):
                    parts = [clean("".join(part.itertext())) for key in ("first", "middle", "last") for part in author.findall(key) if clean("".join(part.itertext()))]
                    if parts:
                        authors.append(" ".join(parts))
                abstract_node = node.find("abstract")
                abstract = clean("".join(abstract_node.itertext()) if abstract_node is not None else "")
                track=_volume_track(clean(volume.get("id")),findings=is_findings)
                row={"title": title, "abstract": abstract, "authors": authors, "published": "", "year": year, "url": paper_url, "pdf_url": paper_url.rstrip("/") + ".pdf", "venue": "EMNLP", "categories":[track], "identifiers": {"doi": clean(node.findtext("doi")), "acl_anthology_id": anthology_id}, "metadata": {"official_xml": source_url,"anthology_volume":clean(volume.get("id"))}}
                set_track(row,track,source="acl_anthology_collection")
                rows.append(row)
    if not rows and authoritative_absence_routes == 2:
        raise AuthoritativeEmptyCatalog(f"ACL Anthology has no EMNLP or Findings volume for {year}")
    missing = [row for row in rows if not abstract_is_real(row.get("abstract"))]
    checkpointed_details(
        spec,
        missing,
        adapter="acl_anthology",
        enrich=_detail,
        workers=worker_count(spec, 8),
    )
    return finish(spec, rows, adapter="acl_anthology", requests=requests, proof="official_acl_anthology_xml_exhausted_and_all_abstracts_present", discovered_count=discovered_count)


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
    legacy_fulltext_schemas=(2, 3), venue_tokens=("emnlp",),
    owner_hosts=("aclanthology.org",),
    owner_path_markers=(".emnlp-", ".findings-emnlp"),
    legacy_metadata_schemas=(2,),
)
