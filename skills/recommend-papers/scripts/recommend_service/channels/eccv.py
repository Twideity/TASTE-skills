from __future__ import annotations
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, abstract_is_real, catalog_response, checkpointed_details, clean, finish, looks_like_title, response, set_track, worker_count
from .shared import explicit_pdf, metadata_authors, metadata_pdf, official_pdf_abstract, values_blob
from ..http import receipt
ID="eccv"; SOURCE="ECVA"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("ecva.net",)
FULLTEXT_OFFICIAL_KINDS=("eccv_ecva_pdf","eccv_virtual_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def _marker(text):
    lines=[clean(line) for line in text.splitlines() if clean(line)]; body=[]; started=False
    stops=("video","poster","chat","bibtex","show more","show less","chat is not available","successful page load")
    for line in lines:
        lower=line.lower()
        if not started:
            if lower=="abstract": started=True
            elif lower.startswith("abstract:"):
                started=True; remainder=clean(line.split(":",1)[1]); body.extend([remainder] if remainder else [])
            continue
        if any(lower==stop or lower.startswith(stop) for stop in stops): break
        body.append(line)
    return clean(" ".join(body))
def _detail(row):
    r=response(row["url"],timeout=30); s=BeautifulSoup(r.text,"html.parser")
    meta=s.find("meta",attrs={"name":"citation_abstract"}); row["abstract"]=clean(meta.get("content")) if meta else _marker(s.get_text("\n",strip=True))
    row["authors"]=metadata_authors(s)
    row["pdf_url"]=metadata_pdf(s,r.url) or row.get("pdf_url","")
    if not abstract_is_real(row.get("abstract")): official_pdf_abstract(row,source="official_eccv_pdf")
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)
def fetch_metadata(spec):
    year=int(spec["years"][0])
    if year%2: raise ValueError("ECCV is held in even-numbered years")
    list_url=f"https://eccv.ecva.net/virtual/{year}/papers.html"; r=catalog_response(list_url,label="ECCV",year=year,not_found_is_authoritative=True); s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set()
    candidate_urls={urljoin(list_url,str(a.get("href") or "")) for a in s.find_all("a",href=True) if "/poster/" in urlparse(urljoin(list_url,str(a.get("href") or ""))).path or "/paper/" in urlparse(urljoin(list_url,str(a.get("href") or ""))).path}
    for a in s.find_all("a",href=True):
        href=str(a.get("href") or ""); title=clean(a.get_text(" ",strip=True)); url=urljoin(list_url,href)
        path=urlparse(url).path
        if not ("/poster/" in path or "/paper/" in path) or url in seen:continue
        seen.add(url)
        if not looks_like_title(title):continue
        row={"title":title,"abstract":"","authors":[],"published":"","year":year,"url":url,"pdf_url":"","venue":"ECCV","categories":["Main Conference"],"identifiers":{},"metadata":{"official_index":list_url,"ecva_collection":f"ECCV{year}"}}
        set_track(row,"Main Conference",source="ecva_virtual_papers_collection")
        rows.append(row)
    page_title=clean(s.title.get_text(" ",strip=True) if s.title else "")
    if not candidate_urls and page_title.lower()==f"eccv {year} papers".lower():
        raise AuthoritativeEmptyCatalog(f"ECCV official {year} papers directory is published but empty")
    checkpointed_details(spec,rows,adapter="eccv_virtual",enrich=_detail,workers=worker_count(spec,16))
    return finish(spec,rows,adapter="eccv_virtual",requests=[receipt(r)],proof="official_ecva_index_exhausted_and_all_details_enriched",discovered_count=len(candidate_urls))
def cached_pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"eccv_ecva_pdf",SOURCE)
    for year,pid,page_year in re.findall(r"ecva\.net/papers/eccv_(\d{4})/papers_ECCV/html/(\d+)_ECCV_(\d{4})_paper\.php",values_blob(paper),re.I):
        if year==page_year:rows.append({"url":f"https://www.ecva.net/papers/eccv_{year}/papers_ECCV/papers/{int(pid):05d}.pdf","kind":"eccv_ecva_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
def pdf_candidates(paper:dict[str,Any]):
    rows=cached_pdf_candidates(paper)
    for page_url in (clean(paper.get("url")), clean((paper.get("metadata") or {}).get("url") if isinstance(paper.get("metadata"),dict) else "")):
        if "eccv.ecva.net/virtual/" not in page_url.lower():continue
        try:
            page=response(page_url,timeout=30); soup=BeautifulSoup(page.text,"html.parser")
            for anchor in soup.find_all("a",href=True):
                url=urljoin(page.url,str(anchor.get("href") or "")); lowered=url.lower()
                if lowered.endswith(".pdf") and not any(token in lowered for token in ("-supp.pdf","supplement","poster","slides")):
                    rows.append({"url":url,"kind":"eccv_virtual_pdf","official_source":SOURCE})
        except Exception:
            continue
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=16,pdf_workers=4,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    cached_pdf_builder=cached_pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,legacy_fulltext_schemas=(2,3),
    owner_hosts=("ecva.net",),accepted_adapters=("eccv_virtual",),
    edition_year_parity=0,legacy_metadata_schemas=(2,),
)
