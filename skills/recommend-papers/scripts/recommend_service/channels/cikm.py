from __future__ import annotations
from typing import Any
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean
from .shared import explicit_pdf
from .acm_shared import cikm_complete_catalog, cikm_official_catalog, fetch_acm_venue
ID="cikm"; SOURCE="ACM Digital Library"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("dl.acm.org",)
FULLTEXT_OFFICIAL_KINDS=("cikm_official_pdf","cikm_acm_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openaire_repository","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("doi",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def fetch_metadata(spec):
    owned=dict(spec,venue_id=ID)
    return fetch_acm_venue(
        owned,venue_name="CIKM",dblp_template="https://dblp.org/db/conf/cikm/cikm{year}.xml",
        official_catalog_fetcher=cikm_official_catalog,complete_catalog_fetcher=cikm_complete_catalog,
        official_route_count=3,retain_official_route_errors=True,
        historical_index_fallback=True,
        final_proof="historical_acm_dblp_proceedings_merged_with_taste_indexed_abstract_enrichment",
    )
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"cikm_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; doi=clean(ids.get("doi"))
    if doi.startswith("10.1145/"):rows.insert(0,{"url":f"https://dl.acm.org/doi/pdf/{doi}","kind":"cikm_acm_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=1,pdf_workers=2,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("cikm.org",),
    completion_evidence_kinds=("official_embedded_abstract_proceedings","official_title_pool","historical_acm_dblp_proceedings"),
)
