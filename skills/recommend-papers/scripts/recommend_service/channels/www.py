from __future__ import annotations
from typing import Any
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean
from .shared import explicit_pdf, google_docs_viewer_url
from .acm_shared import fetch_acm_venue, www_official_catalog
ID="www"; SOURCE="ACM Digital Library"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("dl.acm.org",)
FULLTEXT_OFFICIAL_KINDS=("www_official_pdf","www_acm_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openaire_repository","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("doi",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def fetch_metadata(spec):
    owned=dict(spec,venue_id=ID)
    year=int(owned["years"][0])
    return fetch_acm_venue(
        owned,venue_name="WWW",dblp_template="https://dblp.org/db/conf/www/www{year}.xml",
        count_unique_official_candidates=True,official_catalog_fetcher=www_official_catalog,
        official_route_count=2,official_candidate_count_field="catalog_union_unique_candidate_count",
        historical_index_fallback=year in {2021, 2022, 2023, 2024, 2025},
        dblp_filename_prefix="www",
        final_proof="official_or_historical_acm_doi_bound_www_proceedings_with_exact_identity_abstract_enrichment",
    )
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"www_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; doi=clean(ids.get("doi"))
    if doi.startswith("10.1145/"):
        official_pdf=f"https://dl.acm.org/doi/pdf/{doi}"; viewer_url=google_docs_viewer_url(official_pdf)
        for row in rows:
            if row["url"]==viewer_url:
                row.update({"kind":"www_metadata_pdf","identity_evidence":{"type":"metadata_locator"},"viewer_source_pdf_url":official_pdf})
        rows.insert(0,{"url":official_pdf,"kind":"www_acm_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=8,pdf_workers=2,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("thewebconf.org",),venue_tokens=("the web conference","webconf"),
    completion_evidence_kinds=("official_title_pool","historical_acm_dblp_proceedings"),
)
