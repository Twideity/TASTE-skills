from __future__ import annotations
import re
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .acm_shared import exact_identity_enrich
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError, abstract_is_real, clean, finish, response, set_track, worker_count
from .shared import explicit_pdf, official_pdf_abstract, values_blob
from ..http import get, receipt
from ..storage import DATA_ROOT, read_json, write_json
ID="ijcai"; SOURCE="IJCAI Proceedings"
FULLTEXT_IDENTIFIERS=("doi","ijcai_paper_id"); FULLTEXT_HOSTS=("ijcai.org",)
FULLTEXT_OFFICIAL_KINDS=("ijcai_official_pdf",)
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def _key(v):return re.sub(r"[^a-z0-9]+"," ",clean(v).lower()).strip()
def _checkpoint(year:int,row:dict[str,Any])->Path:
    digest=hashlib.sha256(_key(row.get("title")).encode()).hexdigest()
    return DATA_ROOT/"state"/"venue-staging"/ID/str(year)/"ijcai_proceedings"/f"{digest}.json"
def _extended_abstract_enrich(row:dict[str,Any])->None:
    title=clean(row.get("title")); base=re.sub(r"\s*\(extended abstract\)\s*$","",title,flags=re.I)
    if base==title:return
    identifiers=row.get("identifiers") if isinstance(row.get("identifiers"),dict) else {}
    candidate={**row,"title":base,"abstract":"","identifiers":{key:value for key,value in identifiers.items() if key!="doi"},"metadata":{}}
    exact_identity_enrich(candidate)
    attempts=(candidate.get("metadata") or {}).get("indexed_enrichment") or []
    row.setdefault("metadata",{})["extended_abstract_enrichment"]={"matched_title":base,"abstract_found":abstract_is_real(candidate.get("abstract")),"attempts":attempts}
    if abstract_is_real(candidate.get("abstract")):
        row["abstract"]=clean(candidate.get("abstract")); row["metadata"]["abstract_source"]="exact_title_without_extended_abstract_suffix"
def _enrich(year:int,row:dict[str,Any])->None:
    path=_checkpoint(year,row); saved=read_json(path,{})
    paper=saved.get("paper") if isinstance(saved,dict) else None
    if isinstance(paper,dict) and saved.get("schema_version")==1 and saved.get("year")==year and saved.get("title_key")==_key(row.get("title")) and _key(paper.get("title"))==_key(row.get("title")) and clean(paper.get("year"))==str(year):
        catalog_track=row.get("track"); catalog_categories=row.get("categories"); catalog_metadata=dict(row.get("metadata") or {})
        for key in ("abstract","authors","published","url","pdf_url"):
            if not row.get(key) and paper.get(key): row[key]=paper[key]
        saved_identifiers=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}
        row_identifiers=row.get("identifiers") if isinstance(row.get("identifiers"),dict) else {}
        row["identifiers"]={**saved_identifiers,**row_identifiers}
        saved_metadata=paper.get("metadata") if isinstance(paper.get("metadata"),dict) else {}
        row["metadata"]={**saved_metadata,**catalog_metadata}; row["categories"]=catalog_categories
        set_track(row,catalog_track,source=catalog_metadata.get("track_source"))
        if abstract_is_real(row.get("abstract")): return
    try:
        _detail(row)
    finally:
        write_json(path,{"schema_version":1,"year":year,"title_key":_key(row.get("title")),"complete":abstract_is_real(row.get("abstract")),"paper":row})
def _detail(row):
    identity=re.search(r"/proceedings/(\d{4})/(\d+)/?$",clean(row.get("url")))
    if clean(row.get("pdf_url")) and identity:
        row.setdefault("identifiers",{})["doi"]=f"10.24963/ijcai.{identity.group(1)}/{int(identity.group(2))}"
        official_pdf_abstract(row,source="official_ijcai_pdf")
        if not abstract_is_real(row.get("abstract")):exact_identity_enrich(row)
        if not abstract_is_real(row.get("abstract")):_extended_abstract_enrich(row)
        return
    r=response(row["url"],timeout=40); s=BeautifulSoup(r.text,"html.parser")
    node=s.select_one(".abstract, #abstract, div.col-md-12 > p"); text=clean(node.get_text(" ",strip=True) if node else "")
    row["abstract"]=re.sub(r"^abstract\s*[:—-]?\s*","",text,flags=re.I)
    pdf=s.select_one('meta[name="citation_pdf_url"]'); doi=s.select_one('meta[name="citation_doi"]')
    if pdf: row["pdf_url"]=urljoin(r.url,clean(pdf.get("content")))
    if doi: row.setdefault("identifiers",{})["doi"]=clean(doi.get("content"))
    if not abstract_is_real(row.get("abstract")): official_pdf_abstract(row,source="official_ijcai_pdf")
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)
def _accepted(html,year,url,track):
    s=BeautifulSoup(html,"html.parser"); rows=[]; seen=set(); containers=s.select(".ij-paper"); candidate_count=0
    for node in containers:
        t=node.select_one(".ij-ptitle"); title=clean(t.get_text(" ",strip=True) if t else "")
        if not title or _key(title)=="title tbd":raise IncompleteCatalogError("IJCAI accepted paper container has an unresolved title")
        candidate_count+=1
        if _key(title) in seen:continue
        seen.add(_key(title)); pidnode=node.select_one(".ij-pid"); pid=clean(pidnode.get_text(" ",strip=True) if pidnode else "").lstrip("#")
        authors=[clean(x.get_text(" ",strip=True)) for x in node.select(".ij-author")]; abstract=node.select_one(".ij-abstract")
        row={"title":title,"abstract":clean(abstract.get_text(" ",strip=True) if abstract else ""),"authors":authors,"published":"","year":year,"url":url+(f"#paper-{pid}" if pid else ""),"pdf_url":"","venue":"IJCAI","categories":[clean(x.get_text(" ",strip=True)) for x in node.select(".ij-kw") if clean(x.get_text(" ",strip=True))],"identifiers":{"ijcai_paper_id":pid},"metadata":{"official_accepted_papers_page":url}}
        set_track(row,track,source="ijcai_accepted_track_query")
        rows.append(row)
    for row in rows:
        if not abstract_is_real(row.get("abstract")): exact_identity_enrich(row)
    return rows,candidate_count
def fetch_metadata(spec):
    year=int(spec["years"][0]); list_url=f"https://www.ijcai.org/proceedings/{year}/"; r=get(list_url,timeout=60); requests=[receipt(r)]; rows=[]; by_locator={}
    if r.ok:
        s=BeautifulSoup(r.text,"html.parser")
        wrappers=s.select("div.paper_wrapper")
        for wrapper in wrappers:
            t=wrapper.select_one(".title"); title=clean(t.get_text(" ",strip=True) if t else "")
            if not title or _key(title)=="title tbd":raise IncompleteCatalogError("IJCAI proceedings paper container has an unresolved title")
            authors=wrapper.select_one(".authors"); detail=wrapper.select_one("a[href*='/proceedings/'][href]"); pdf=wrapper.find("a",string=re.compile("pdf",re.I))
            section=wrapper.find_parent(class_="section")
            track_node=section.select_one(".section_title") if section else None
            track=clean(track_node.get_text(" ",strip=True) if track_node else "")
            row={"title":title,"abstract":"","authors":[clean(authors.get_text(" ",strip=True))] if authors else [],"published":"","year":year,"url":urljoin(list_url,str(detail.get("href"))) if detail else "","pdf_url":urljoin(list_url,str(pdf.get("href"))) if pdf else "","venue":"IJCAI","categories":[track] if track else [],"identifiers":{},"metadata":{"official_index":list_url}}
            set_track(row,track,source="ijcai_proceedings_section")
            locator=clean(row.get("url") or row.get("pdf_url"))
            if locator and locator in by_locator:
                existing=by_locator[locator]
                if _key(existing.get("title"))!=_key(title):raise IncompleteCatalogError(f"IJCAI {year} locator maps to conflicting titles: {locator}")
                tracks=sorted({clean(existing.get("track")),track}-{""})
                combined="; ".join(tracks); existing["categories"]=tracks
                set_track(existing,combined,source="ijcai_proceedings_cross_listed_sections")
                existing.setdefault("metadata",{})["official_cross_listed_tracks"]=tracks
                continue
            if locator:by_locator[locator]=row
            rows.append(row)
    if rows:
        with ThreadPoolExecutor(max_workers=max(1,min(worker_count(spec,8),len(rows)))) as pool:list(pool.map(lambda row:_enrich(year,row),rows))
        result,details=finish(spec,rows,adapter="ijcai_proceedings",requests=requests,proof="official_ijcai_index_exhausted_and_all_details_enriched",discovered_count=len(rows))
        details["catalog_container_count"]=len(wrappers); details["cross_listed_container_count"]=len(wrappers)-len(rows)
        return result,details
    if r.ok and wrappers:
        raise IncompleteCatalogError(f"IJCAI proceedings exposed {len(wrappers)} paper containers but none parsed")
    url=f"https://{year}.ijcai.org/accepted-papers/"; accepted=get(url,timeout=60)
    if accepted.status_code==404 and r.status_code==404: raise AuthoritativeEmptyCatalog(f"IJCAI has no proceedings or accepted-paper catalog for {year}")
    if accepted.status_code==404 and not r.ok: r.raise_for_status()
    accepted.raise_for_status(); requests.append(receipt(accepted)); accepted_soup=BeautifulSoup(accepted.text,"html.parser")
    track_links=[]
    for link in accepted_soup.select("nav.ij-tracks a.ij-pill[href]"):
        href=urljoin(accepted.url,str(link.get("href") or "")); label=clean(link.get_text(" ",strip=True)); count_node=link.select_one(".n")
        if count_node: label=clean(label.replace(clean(count_node.get_text(" ",strip=True)),""))
        if label and not href.endswith("ijtrack=all"): track_links.append((label,href))
    if not track_links:
        raise IncompleteCatalogError(
            f"IJCAI {year} accepted-paper page exposes no official per-track navigation"
        )
    else:
        rows=[];discovered_count=0;seen_titles=set()
        for track,track_url in track_links:
            page=accepted if track_url==accepted.url else get(track_url,timeout=60)
            if page is not accepted:
                page.raise_for_status();requests.append(receipt(page))
            page_rows,page_count=_accepted(page.text,year,track_url,track)
            discovered_count+=page_count
            for row in page_rows:
                key=_key(row.get("title"))
                if key in seen_titles:raise IncompleteCatalogError(f"IJCAI {year} accepted track pages duplicate paper: {row.get('title')}")
                seen_titles.add(key);rows.append(row)
    return finish(spec,rows,adapter="ijcai_accepted_papers",requests=requests,proof="official_ijcai_accepted_papers_page_exhausted",discovered_count=discovered_count)
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"ijcai_official_pdf",SOURCE)
    for year,pid in re.findall(r"ijcai\.org/proceedings/(\d{4})/(\d+)",values_blob(paper)):
        rows.append({"url":f"https://www.ijcai.org/proceedings/{year}/{int(pid):04d}.pdf","kind":"ijcai_official_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=5,metadata_workers=8,pdf_workers=4,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("ijcai.org",),
)
