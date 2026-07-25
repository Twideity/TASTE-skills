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
ID="icml"; SOURCE="ICML / PMLR / OpenReview"

def _marker(text,start,ends):
    lines=[clean(line) for line in text.splitlines() if clean(line)]; body=[]; started=False; stops={clean(x).lower() for x in ends}
    for line in lines:
        lower=line.lower()
        if not started:
            if lower==start.lower(): started=True
            elif lower.startswith(f"{start.lower()}:"):
                started=True; remainder=clean(line.split(":",1)[1]); body.extend([remainder] if remainder else [])
            continue
        if lower in stops: break
        body.append(line)
    return "\n".join(body)

def _detail(row):
    r=response(row["url"],timeout=30); s=BeautifulSoup(r.text,"html.parser"); text=s.get_text("\n",strip=True)
    meta=s.find("meta",attrs={"name":"citation_abstract"})
    row["abstract"]=clean(meta.get("content")) if meta else _marker(text,"Abstract",["Video","Poster","Chat","BibTeX"])
    row["authors"]=metadata_authors(s)
    row["pdf_url"]=metadata_pdf(s,r.url) or row.get("pdf_url","")
    if not abstract_is_real(row.get("abstract")): official_pdf_abstract(row,source="official_icml_pdf")
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)

def fetch_metadata(spec):
    year=int(spec["years"][0]); list_url=f"https://icml.cc/virtual/{year}/papers.html"; r=catalog_response(list_url,label="ICML",year=year,timeout=90,not_found_is_authoritative=True)
    s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set(); discovered=set()
    for a in s.find_all("a",href=True):
        href=str(a.get("href") or ""); title=clean(a.get_text(" ",strip=True)); url=urljoin(list_url,href)
        if not any(x in href for x in ("/poster/","/oral/","/paper/","/spotlight/")) or url in discovered: continue
        discovered.add(url)
        if not looks_like_title(title): continue
        seen.add(url); presentation=next((label for marker,label in (("/oral/","oral"),("/spotlight/","spotlight"),("/poster/","poster")) if marker in href),"paper")
        rows.append({"title":title,"abstract":"","authors":[],"published":f"{year}-01-01","year":year,"url":url,"pdf_url":"","venue":"ICML","categories":[],"presentation_type":presentation,"identifiers":{},"metadata":{"official_index":list_url,"presentation_type":presentation}})
    checkpointed_details(spec,rows,adapter="icml_official_virtual",enrich=_detail,workers=worker_count(spec,16))
    return finish(spec,rows,adapter="icml_official_virtual",requests=[receipt(r)],proof="official_icml_virtual_index_exhausted_and_all_details_enriched",discovered_count=len(discovered))

def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"icml_official_pdf",SOURCE)
    for volume,pid in re.findall(r"proceedings\.mlr\.press/(v\d+)/([A-Za-z0-9_.-]+)\.html",values_blob(paper)):
        rows.extend([{"url":f"https://proceedings.mlr.press/{volume}/{pid}/{pid}.pdf","kind":"icml_pmlr_pdf","official_source":SOURCE},{"url":f"https://raw.githubusercontent.com/mlresearch/{volume}/main/assets/{pid}/{pid}.pdf","kind":"icml_pmlr_raw_pdf","official_source":SOURCE}])
    return list({r["url"]:r for r in rows}.values())
CHANNEL=Channel(ID,"conference",fetch_metadata,3,16,4,SOURCE,complete_abstract_catalog,pdf_candidates,CONFERENCE_METADATA_FIELDS)
