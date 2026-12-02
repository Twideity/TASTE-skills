from __future__ import annotations
from typing import Any
import re
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean, set_track, IncompleteCatalogError
from .shared import explicit_pdf
from .acm_shared import resolve_acm_paper, cikm_complete_catalog, cikm_official_catalog, fetch_acm_venue
from ..http import get, receipt
ID="cikm"; SOURCE="ACM Digital Library"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("dl.acm.org",)
FULLTEXT_OFFICIAL_KINDS=("cikm_official_pdf","cikm_acm_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openaire_repository","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("doi",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
# Edition website locations are source configuration, not acquisition exceptions.
EDITION_SITES={2026:"https://cikm2026.diag.uniroma1.it/"}
PAPER_TRACKS={"FULL","SHORT","APPLIED","RESOURCE","DEMO"}

def _program_rows(html,source_url,year):
    soup=BeautifulSoup(html,"html.parser");nodes=soup.select(".paper")
    rows=[];seen=set();excluded=Counter()
    for node in nodes:
        badge=node.select_one(".badge");track=clean(badge.get_text(" ",strip=True) if badge else "")
        title_node=node.select_one(".ptitle");title=clean(title_node.get_text(" ",strip=True) if title_node else "")
        link=title_node.get("href","") if title_node else ""
        match=re.fullmatch(r"https://(?:doi[.]org/|dl[.]acm[.]org/doi/)(10[.]1145/[^?#]+)",link)
        if not match:
            if track in PAPER_TRACKS:raise IncompleteCatalogError("Official CIKM paper entry lacks its declared DOI")
            excluded[track or "unlabelled"]+=1;continue
        doi=match.group(1)
        if doi in seen:raise IncompleteCatalogError("Official CIKM program repeats a publication DOI")
        if not title or not track:raise IncompleteCatalogError("Official CIKM paper lacks title or track")
        seen.add(doi);abstract=node.select_one(".abstxt")
        row={"title":title,"abstract":clean(abstract.get_text(" ",strip=True) if abstract else ""),
             "authors":[clean(n.get_text(" ",strip=True)) for n in node.select(".pauth .au")],
             "published":"","year":year,"venue":"CIKM","url":link,"pdf_url":"https://dl.acm.org/doi/pdf/"+doi,
             "identifiers":{"doi":doi},"categories":[track],
             "metadata":{"official_program_source":source_url,"official_submission_id":node.get("data-pid"),
                         "publication_status":"accepted","metadata_source":"official_program"}}
        set_track(row,track,source="cikm_official_program_badge");rows.append(row)
    return rows,{"program_entry_count":len(nodes),"catalog_candidate_count":len(rows),
                 "excluded_nonpublication_program_items":dict(excluded),
                 "completion_evidence_kind":"official_program_with_embedded_abstracts",
                 "exhaustion_proof":"official_program_paper_containers_exhausted_with_doi_authors_and_abstracts",
                 "coverage_scope":"DOI-bound papers in the official program; nonpublication sessions and event descriptions excluded"}

def _complete_catalog(year):
    if year not in EDITION_SITES:return cikm_complete_catalog(year)
    url=urljoin(EDITION_SITES[year],"program/")
    response=get(url,timeout=90);response.raise_for_status()
    rows,proof=_program_rows(response.text,response.url,year)
    if not rows:raise IncompleteCatalogError("Official CIKM program exposes no publication entries")
    return rows,[{**receipt(response),**proof}]

def fetch_metadata(spec):
    owned=dict(spec,venue_id=ID)
    return fetch_acm_venue(
        owned,venue_name="CIKM",dblp_template="https://dblp.org/db/conf/cikm/cikm{year}.xml",
        official_catalog_fetcher=cikm_official_catalog,complete_catalog_fetcher=_complete_catalog,
        official_route_count=3,retain_official_route_errors=True,
        historical_index_fallback=int(owned["years"][0]) < datetime.now(timezone.utc).year,
        final_proof="historical_acm_dblp_proceedings_merged_with_taste_indexed_abstract_enrichment",
    )
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"cikm_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; doi=clean(ids.get("doi"))
    if doi.startswith("10.1145/"):rows.insert(0,{"url":f"https://dl.acm.org/doi/pdf/{doi}","kind":"cikm_acm_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=6,metadata_workers=1,pdf_workers=2,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    fulltext_resolver=resolve_acm_paper,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("cikm.org",),
    completion_evidence_kinds=("official_program_with_embedded_abstracts","official_embedded_abstract_proceedings","official_title_pool","historical_acm_dblp_proceedings"),
)
