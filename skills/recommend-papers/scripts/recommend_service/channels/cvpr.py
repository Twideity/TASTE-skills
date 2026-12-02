from __future__ import annotations
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import IncompleteCatalogError, abstract_is_real, catalog_response, checkpointed_details, clean, finish, set_track, worker_count
from .arxiv import exact_title_match as arxiv_exact_title_match
from .shared import explicit_pdf, official_pdf_abstract, values_blob
from ..http import get, receipt
ID = "cvpr"; SOURCE = "CVF Open Access"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("openaccess.thecvf.com",)
FULLTEXT_URL_PATTERNS=(r"/(?:content/cvpr\d+|content_cvpr_\d+)/",)
FULLTEXT_OFFICIAL_KINDS=("cvpr_cvf_pdf",)
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,official_url_patterns=FULLTEXT_URL_PATTERNS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)

def _detail(row):
    r=get(row["url"],timeout=45); metadata=row.setdefault("metadata",{}); metadata["detail_receipt"]=receipt(r)
    if r.ok:
        s=BeautifulSoup(r.text,"html.parser"); node=s.select_one("#abstract"); row["abstract"]=clean(node.get_text(" ",strip=True) if node else "")
    elif r.status_code!=404:
        r.raise_for_status()
    pdf_not_found=False
    if not abstract_is_real(row.get("abstract")):
        try: official_pdf_abstract(row,source="official_cvf_pdf")
        except Exception as exc:
            response_status=getattr(getattr(exc,"response",None),"status_code",None)
            metadata["abstract_pdf_error"]={"error_type":type(exc).__name__,"status_code":response_status,"message":str(exc)[:300]}
            if response_status!=404: raise
            pdf_not_found=True
    if not abstract_is_real(row.get("abstract")):
        matched,lookup=arxiv_exact_title_match(row); metadata["arxiv_abstract_lookup"]=lookup
        if matched is not None:
            row["abstract"]=clean(matched.get("abstract"))
            matched_ids=matched.get("identifiers") if isinstance(matched.get("identifiers"),dict) else {}
            row.setdefault("identifiers",{}).update({key:value for key,value in matched_ids.items() if key.startswith("arxiv_") and clean(value)})
            metadata["abstract_source"]="arxiv_exact_title"
    if r.status_code==404 and pdf_not_found and not abstract_is_real(row.get("abstract")):
        metadata["official_not_found"]=True
        metadata["access_status"]="not_obtained"
        metadata["abstract_status"]="missing_after_public_source_attempts"

def _official_paper_url(url,year):
    path=urlparse(url).path
    return bool(re.fullmatch(
        rf"/(?:content/CVPR{year}|content_cvpr_{year})/html/[^/]+_CVPR_{year}_paper\.html",
        path,
        re.I,
    ))

def cvf_index_record(node, list_url):
    """Read one paper and its author/PDF links from the CVF table of contents."""
    title = clean(node.get_text(" ", strip=True))
    url = urljoin(list_url, node["href"])
    if not title:
        raise IncompleteCatalogError(f"CVF official paper entry has an empty title: {url}")
    authors, pdf = [], ""
    for sibling in node.find_parent("dt").next_siblings:
        if sibling.name == "dt":
            break
        if sibling.name != "dd":
            continue
        if not authors:
            authors = [clean(a.get_text(" ", strip=True)) for a in sibling.select("form.authsearch a, a[onclick*='authsearch']")
                       if clean(a.get_text(" ", strip=True))]
        link = sibling.find("a", href=re.compile(r"\.pdf(?:$|[?#])", re.I))
        if link:
            pdf = urljoin(list_url, link["href"])
            break
    return {"title": title, "abstract": "", "authors": authors, "url": url, "pdf_url": pdf}

def fetch_metadata(spec):
    year=int(spec["years"][0]); list_url=f"https://openaccess.thecvf.com/CVPR{year}?day=all"
    r=catalog_response(list_url,label="CVPR",year=year,not_found_is_authoritative=True); s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set()
    candidate_urls={url for node in s.select("dt.ptitle a[href], dt a[href]") if _official_paper_url((url:=urljoin(list_url,str(node.get("href") or ""))),year)}
    for node in s.select("dt.ptitle a[href], dt a[href]"):
        url=urljoin(list_url,str(node.get("href") or ""))
        if not _official_paper_url(url,year): continue
        if url in seen: continue
        seen.add(url)
        row={**cvf_index_record(node,list_url),"published":"","year":year,"venue":"CVPR","categories":["Main Conference"],"identifiers":{},"metadata":{"official_index":list_url,"cvf_collection":f"CVPR{year}"}}
        set_track(row,"Main Conference",source="cvf_collection_namespace")
        rows.append(row)
    checkpointed_details(spec,rows,adapter="cvf_openaccess",enrich=_detail,workers=worker_count(spec,8))
    gaps=[row for row in rows if row.get("metadata",{}).get("official_not_found") is True]
    result,details=finish(spec,rows,adapter="cvf_openaccess",requests=[receipt(r)],proof="official_cvf_index_exhausted_with_explicit_metadata_gaps",discovered_count=len(candidate_urls))
    details["official_access_gaps"]=[{"title":clean(row.get("title")),"url":row["url"],"reason":"official_detail_and_pdf_not_found"} for row in gaps]
    details["official_index_candidate_count"]=len(candidate_urls)
    details["coverage_scope"]="CVPR main-conference papers in the official CVF index; workshops excluded"
    return result,details

def pdf_candidates(paper: dict[str,Any]):
    rows=explicit_pdf(paper,"cvpr_cvf_pdf",SOURCE)
    for event,pid in re.findall(r"openaccess\.thecvf\.com/content/([^/]+)/html/([^\"'<>\s]+)\.html",values_blob(paper)):
        rows.append({"url":f"https://openaccess.thecvf.com/content/{event}/papers/{pid}.pdf","kind":"cvpr_cvf_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=5,metadata_workers=8,pdf_workers=6,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    official_fulltext_url_patterns=FULLTEXT_URL_PATTERNS,
    fulltext_schema=4,
    owner_hosts=("openaccess.thecvf.com",),owner_path_markers=("/content/cvpr",),
)
