from __future__ import annotations
import re
from typing import Any
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import abstract_is_real, catalog_response, checkpointed_details, clean, finish, looks_like_title, response, set_track, worker_count
from .shared import explicit_pdf, official_pdf_abstract, values_blob
from ..http import receipt
ID = "iccv"; SOURCE = "CVF Open Access"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("openaccess.thecvf.com",)
FULLTEXT_URL_PATTERNS=(r"/(?:content/iccv\d+|content_iccv_\d+)/",)
FULLTEXT_OFFICIAL_KINDS=("iccv_cvf_pdf",)
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,official_url_patterns=FULLTEXT_URL_PATTERNS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)

def _detail(row):
    r=response(row["url"],timeout=45); s=BeautifulSoup(r.text,"html.parser")
    node=s.select_one("#abstract"); row["abstract"]=clean(node.get_text(" ",strip=True) if node else "")
    if not abstract_is_real(row.get("abstract")): official_pdf_abstract(row,source="official_cvf_pdf")
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)

def fetch_metadata(spec):
    year=int(spec["years"][0]); list_url=f"https://openaccess.thecvf.com/ICCV{year}?day=all"
    r=catalog_response(list_url,label="ICCV",year=year,not_found_is_authoritative=True); s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set()
    candidate_urls={urljoin(list_url,str(node.get("href") or "")) for node in s.select("dt.ptitle a[href], dt a[href]")}
    for node in s.select("dt.ptitle a[href], dt a[href]"):
        title=clean(node.get_text(" ",strip=True)); url=urljoin(list_url,str(node.get("href") or ""))
        if url in seen: continue
        seen.add(url)
        if not looks_like_title(title): continue
        parent=node.find_parent("dt"); authors=[]; pdf=""
        for sibling in parent.find_next_siblings(["dd","dt"]) if parent else []:
            if sibling.name=="dt": break
            if not authors: authors=[clean(a.get_text(" ",strip=True)) for a in sibling.select("form.authsearch a, a[onclick*='authsearch']") if clean(a.get_text(" ",strip=True))]
            link=sibling.find("a",href=re.compile(r"\.pdf(?:$|[?#])",re.I))
            if link: pdf=urljoin(list_url,str(link.get("href"))); break
        row={"title":title,"abstract":"","authors":authors,"published":"","year":year,"url":url,"pdf_url":pdf,"venue":"ICCV","categories":["Main Conference"],"identifiers":{},"metadata":{"official_index":list_url,"cvf_collection":f"ICCV{year}"}}
        set_track(row,"Main Conference",source="cvf_collection_namespace")
        rows.append(row)
    checkpointed_details(spec,rows,adapter="cvf_openaccess",enrich=_detail,workers=worker_count(spec,8))
    return finish(spec,rows,adapter="cvf_openaccess",requests=[receipt(r)],proof="official_cvf_index_exhausted_and_all_details_enriched",discovered_count=len(candidate_urls))

def pdf_candidates(paper: dict[str,Any]):
    rows=explicit_pdf(paper,"iccv_cvf_pdf",SOURCE)
    for event,pid in re.findall(r"openaccess\.thecvf\.com/content/([^/]+)/html/([^\"'<>\s]+)\.html",values_blob(paper)):
        rows.append({"url":f"https://openaccess.thecvf.com/content/{event}/papers/{pid}.pdf","kind":"iccv_cvf_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=8,pdf_workers=6,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    official_fulltext_url_patterns=FULLTEXT_URL_PATTERNS,
    fulltext_schema=4,legacy_fulltext_schemas=(2,3),
    owner_hosts=("openaccess.thecvf.com",),owner_path_markers=("/content/iccv",),
    edition_year_parity=1,legacy_metadata_schemas=(2,),
)
