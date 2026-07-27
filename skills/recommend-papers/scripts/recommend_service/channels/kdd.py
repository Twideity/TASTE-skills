from __future__ import annotations
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS, annual_metadata_cache_path
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError, clean, set_track
from .shared import explicit_pdf
from .acm_shared import fetch_acm_venue
from ..http import get, receipt
ID="kdd"; SOURCE="ACM Digital Library"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("dl.acm.org",)
FULLTEXT_OFFICIAL_KINDS=("kdd_official_pdf","kdd_acm_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openaire_repository","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("doi",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
TRACK_LABELS={"rtp":"Research","ads":"Applied Data Science","dtb":"Datasets and Benchmarks","ais":"AI for Sciences","bsi":"Blue Sky Ideas"}
_ANNUAL_CACHE_PATH=annual_metadata_cache_path(ID)
WORDPRESS_TRACK_LABELS={
    "research track papers":"Research",
    "applied data science ads track papers":"Applied Data Science",
    "datasets and benchmarks track papers":"Datasets and Benchmarks",
    "ai for sciences track papers":"AI for Sciences",
    "blue sky ideas track papers":"Blue Sky Ideas",
}

def _authors(value: Any) -> list[str]:
    authors=[]
    for part in clean(value).split(";"):
        name=re.sub(r"\s+\(.*\)\s*$","",clean(part)).strip()
        if name: authors.append(name)
    return authors

def metadata_cache_path(spec: dict[str,Any]):
    path=_ANNUAL_CACHE_PATH(spec)
    return path.with_name(f"{path.stem}-latest-usable{path.suffix}") if spec.get("latest_usable_year") is True else path

def _wordpress_catalog(year: int, prior_receipts: list[dict[str,Any]]):
    root_url=f"https://kdd.org/kdd{year}/"
    root=get(root_url,timeout=120,headers={"User-Agent":"Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)"})
    receipts=[*prior_receipts,receipt(root)]
    if root.status_code==404:
        if prior_receipts and all(item.get("status_code")==404 for item in prior_receipts):
            raise AuthoritativeEmptyCatalog(f"KDD has no published official catalog for {year}")
        return [],receipts
    root.raise_for_status()
    soup=BeautifulSoup(root.content.decode("utf-8"),"html.parser")
    track_pages={}
    unknown=[]
    for anchor in soup.find_all("a",href=True):
        label=clean(anchor.get_text(" ",strip=True)); normalized=re.sub(r"[^a-z0-9]+"," ",label.lower()).strip()
        if "track papers" not in normalized:continue
        track=WORDPRESS_TRACK_LABELS.get(normalized)
        url=urljoin(root.url,str(anchor.get("href") or ""))
        path=urlparse(url).path.rstrip("/")
        if not path.startswith(f"/kdd{year}/") or "call-for" in path:continue
        if not track:
            unknown.append(label)
            continue
        track_pages[url]=track
    if unknown:
        raise IncompleteCatalogError(f"KDD {year} official site exposes unknown paper tracks: {unknown[:5]}")
    if not track_pages:
        return [],receipts
    rows=[]; seen=set(); page_counts={}
    for url,track in track_pages.items():
        page=get(url,timeout=120,headers={"User-Agent":"Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)"})
        page.raise_for_status(); page_soup=BeautifulSoup(page.content.decode("utf-8"),"html.parser")
        tables=page_soup.select("main table"); tabs=[clean(node.get_text(" ",strip=True)) for node in page_soup.select("main .plethoraplugins-tabs > ul > li > a")]
        if not tables or (tabs and len(tabs)!=len(tables)) or (not tabs and len(tables)!=1):
            raise IncompleteCatalogError(f"KDD {year} official {track} page has an unknown cycle/table structure")
        cycles=tabs or [""]
        page_count=0
        for table,cycle in zip(tables,cycles):
            table_rows=table.select("tbody > tr")
            if not table_rows or len(table_rows)%2:
                raise IncompleteCatalogError(f"KDD {year} official {track} {cycle} table has unmatched paper/author rows")
            for offset in range(0,len(table_rows),2):
                paper_node=table_rows[offset]; author_node=table_rows[offset+1]; title_node=paper_node.find("strong")
                title=clean(title_node.get_text(" ",strip=True) if title_node else "")
                doi_match=re.search(r"10\.\d{4,9}/[^\s<>]+",paper_node.get_text(" ",strip=True),re.I)
                doi=doi_match.group(0).rstrip(".,)") if doi_match else ""; authors=_authors(author_node.get_text(" ",strip=True))
                identity=doi.lower()
                if not title or not identity or not authors:
                    raise IncompleteCatalogError(f"KDD {year} official {track} catalog has incomplete paper metadata")
                if identity in seen:
                    raise IncompleteCatalogError(f"KDD {year} official track pages duplicate DOI: {doi}")
                seen.add(identity); page_count+=1
                row={"title":title,"abstract":"","authors":authors,"published":"","year":year,"url":f"https://doi.org/{doi}","pdf_url":f"https://dl.acm.org/doi/pdf/{doi}","venue":"KDD","categories":[track],"identifiers":{"doi":doi},"metadata":{"official_papers_source":page.url}}
                if cycle:row["metadata"]["acceptance_cycle"]=cycle
                set_track(row,track,source="kdd_official_track_page")
                rows.append(row)
        page_receipt=receipt(page); page_receipt.update({"catalog_candidate_count":page_count,"catalog_parsed_count":page_count,"catalog_track":track,"catalog_cycles":tabs}); receipts.append(page_receipt); page_counts[track]=page_count
    receipts[-1].update({"catalog_union_unique_candidate_count":len(seen),"catalog_union_parsed_count":len(rows),"catalog_track_page_count":len(track_pages),"catalog_track_counts":page_counts})
    return rows,receipts

def _official_catalog(year: int, *, latest_usable_cycle: bool = False):
    if year==2025:return _wordpress_catalog(year,[])
    url=f"https://kdd{year}.kdd.org/papers/"
    response=get(url,timeout=120,headers={"User-Agent":"Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)"})
    request_receipt=receipt(response)
    if response.status_code==404:return _wordpress_catalog(year,[request_receipt])
    response.raise_for_status()
    arrays=[]
    for match in re.finditer(r"const\s+(cycle\d+Papers)\s*=\s*",response.text):
        try: values,_=json.JSONDecoder().raw_decode(response.text,match.end())
        except json.JSONDecodeError as exc:
            raise IncompleteCatalogError(f"KDD {year} official paper array is malformed: {match.group(1)}") from exc
        if not isinstance(values,list):
            raise IncompleteCatalogError(f"KDD {year} official paper array is not a list: {match.group(1)}")
        arrays.append((match.group(1),values))
    if not arrays:return _wordpress_catalog(year,[request_receipt])
    available_arrays=[name for name,_values in arrays]
    if latest_usable_cycle:
        arrays=[min(arrays,key=lambda item:int(re.search(r"\d+",item[0]).group(0)))]
    rows=[]; seen=set(); withdrawn=0; raw_count=0
    for cycle,values in arrays:
        raw_count+=len(values)
        for item in values:
            if not isinstance(item,dict):
                raise IncompleteCatalogError(f"KDD {year} official catalog contains a malformed record")
            title=clean(item.get("title")); detail_url=clean(item.get("url")); authors=_authors(item.get("authors"))
            if title.lower().startswith("**withdrawn/"):
                withdrawn+=1
                continue
            doi_match=re.search(r"10\.\d{4,9}/[^\s<>]+",detail_url,re.I)
            doi=doi_match.group(0).rstrip(".,)") if doi_match else ""
            identity=doi.lower()
            if not title or not identity or not authors:
                raise IncompleteCatalogError(f"KDD {year} official catalog has incomplete paper metadata")
            if identity in seen: continue
            seen.add(identity)
            track_code=clean(item.get("track")).lower(); track=TRACK_LABELS.get(track_code)
            if not track:
                raise IncompleteCatalogError(f"KDD {year} official catalog has an unknown track code: {track_code}")
            row={"title":title,"abstract":"","authors":authors,"published":"","year":year,"url":detail_url,"pdf_url":f"https://dl.acm.org/doi/pdf/{doi}","venue":"KDD","categories":[track],"identifiers":{"doi":doi},"metadata":{"official_papers_source":url,"acceptance_cycle":cycle,"track_code":track_code}}
            set_track(row,track,source="kdd_official_catalog_track")
            rows.append(row)
    request_receipt.update({"catalog_candidate_count":raw_count,"catalog_unique_candidate_count":len(rows),"catalog_union_unique_candidate_count":len(rows),"catalog_withdrawn_count":withdrawn,"catalog_duplicate_count":raw_count-withdrawn-len(rows),"catalog_parsed_count":len(rows),"catalog_available_arrays":available_arrays,"catalog_arrays":[name for name,_values in arrays]})
    return rows,[request_receipt]

def fetch_metadata(spec):
    owned=dict(spec,venue_id=ID)
    latest_usable_cycle=spec.get("latest_usable_year") is True
    rows,details=fetch_acm_venue(
        owned,venue_name="KDD",dblp_template="https://dblp.org/db/conf/kdd/kdd{year}.xml",
        count_unique_official_candidates=True,
        official_catalog_fetcher=lambda year:_official_catalog(year,latest_usable_cycle=latest_usable_cycle),
        official_route_count=1,official_candidate_count_field="catalog_union_unique_candidate_count",
        final_proof=(
            "official_acceptance_cycle_exhausted_with_exact_identity_abstract_enrichment"
            if latest_usable_cycle else
            "official_accepted_pool_merged_with_dblp_and_taste_indexed_abstract_enrichment"
        ),
    )
    if latest_usable_cycle:
        selected_cycles=sorted({clean((row.get("metadata") or {}).get("acceptance_cycle")) for row in rows})
        details["catalog_scope"]={"kind":"official_acceptance_cycle","selected_cycles":selected_cycles,"all_tracks_in_scope":True}
    return rows,details
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"kdd_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; doi=clean(ids.get("doi"))
    if doi.startswith("10.1145/"):rows.insert(0,{"url":f"https://dl.acm.org/doi/pdf/{doi}","kind":"kdd_acm_pdf","official_source":SOURCE})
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
    owner_hosts=("kdd.org",),venue_tokens=("sigkdd",),
    completion_evidence_kinds=("official_title_pool",),
    metadata_cache_path=metadata_cache_path,
)
