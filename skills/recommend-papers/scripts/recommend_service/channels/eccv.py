from __future__ import annotations
import re
from typing import Any
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS, Channel
from .conference_common import complete_abstract_catalog
from .runtime import abstract_is_real, catalog_response, checkpointed_details, clean, finish, looks_like_title, response, worker_count
from .shared import explicit_pdf, metadata_authors, metadata_pdf, official_pdf_abstract, values_blob
from ..http import receipt
ID="eccv"; SOURCE="ECVA"
def _marker(text):
    lines=[clean(line) for line in text.splitlines() if clean(line)]; body=[]; started=False
    for line in lines:
        lower=line.lower()
        if not started:
            if lower=="abstract": started=True
            elif lower.startswith("abstract:"):
                started=True; remainder=clean(line.split(":",1)[1]); body.extend([remainder] if remainder else [])
            continue
        if lower in {"video","poster","chat","bibtex"}: break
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
    list_url=f"https://eccv.ecva.net/virtual/{year}/papers.html"; r=catalog_response(list_url,label="ECCV",year=year,not_found_is_authoritative=True); s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set(); discovered=set()
    for a in s.find_all("a",href=True):
        href=str(a.get("href") or ""); title=clean(a.get_text(" ",strip=True)); url=urljoin(list_url,href)
        if not ("/poster/" in href or "/paper/" in href) or url in discovered:continue
        discovered.add(url)
        if not looks_like_title(title):continue
        seen.add(url); rows.append({"title":title,"abstract":"","authors":[],"published":f"{year}-01-01","year":year,"url":url,"pdf_url":"","venue":"ECCV","categories":[],"identifiers":{},"metadata":{"official_index":list_url}})
    checkpointed_details(spec,rows,adapter="eccv_virtual",enrich=_detail,workers=worker_count(spec,16))
    return finish(spec,rows,adapter="eccv_virtual",requests=[receipt(r)],proof="official_ecva_index_exhausted_and_all_details_enriched",discovered_count=len(discovered))
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"eccv_ecva_pdf",SOURCE)
    for year,pid,page_year in re.findall(r"ecva\.net/papers/eccv_(\d{4})/papers_ECCV/html/(\d+)_ECCV_(\d{4})_paper\.php",values_blob(paper),re.I):
        if year==page_year:rows.append({"url":f"https://www.ecva.net/papers/eccv_{year}/papers_ECCV/papers/{int(pid):05d}.pdf","kind":"eccv_ecva_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=Channel(ID,"conference",fetch_metadata,3,16,4,SOURCE,complete_abstract_catalog,pdf_candidates,CONFERENCE_METADATA_FIELDS,edition_year_parity=0)
