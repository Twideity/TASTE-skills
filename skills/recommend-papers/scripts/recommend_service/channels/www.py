from __future__ import annotations
from typing import Any
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean, set_track, IncompleteCatalogError
from .shared import explicit_pdf, google_docs_viewer_url
from .acm_shared import resolve_acm_paper, fetch_acm_venue, www_official_catalog
from ..http import get, receipt
from ..storage import METADATA_CACHE_ROOT,read_json,write_json,now_iso
from datetime import datetime, timezone
ID="www"; SOURCE="ACM Digital Library"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("dl.acm.org",)
FULLTEXT_OFFICIAL_KINDS=("www_official_pdf","www_acm_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openaire_repository","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("doi",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def _sigweb_rows(page_html, source_url, year):
    soup=BeautifulSoup(page_html,"html.parser")
    anchors=soup.select('h3 a.DLtitleLink[href*="dl.acm.org/doi/"]')
    rows=[];seen=set()
    for anchor in anchors:
        doi=re.search(r"10[.]1145/\d+[.]\d+",anchor["href"])
        if not doi:raise IncompleteCatalogError("SIGWEB paper has no article DOI")
        doi=doi.group(0)
        if doi in seen:raise IncompleteCatalogError("SIGWEB repeats a paper DOI")
        seen.add(doi);heading=anchor.parent;authors=[];abstract=""
        for node in heading.next_siblings:
            if getattr(node,"name",None) in {"h2","h3"}:break
            if getattr(node,"name",None)=="ul" and "DLauthors" in node.get("class",[]):
                authors=[clean(x.get_text(" ",strip=True)) for x in node.select("li")]
            if getattr(node,"name",None)=="div" and "DLabstract" in node.get("class",[]):
                abstract=clean(node.get_text(" ",strip=True))
        section=heading.find_previous("h2")
        track=re.sub(r"^SESSION:\s*","",clean(section.get_text(" ",strip=True) if section else "Proceedings"),flags=re.I)
        row={"title":clean(anchor.get_text(" ",strip=True)),"authors":authors,"abstract":abstract,"year":year,"published":"","venue":"WWW",
             "url":anchor["href"],"pdf_url":f"https://dl.acm.org/doi/pdf/{doi}","identifiers":{"doi":doi},"categories":[track],
             "metadata":{"official_proceedings_source":source_url}}
        set_track(row,track,source="sigweb_official_proceedings_session");rows.append(row)
    return rows

def _sigweb_proceedings(year, allow_partial=False):
    index=get("https://www.sigweb.org/the-web-conf/",timeout=60);index.raise_for_status()
    soup=BeautifulSoup(index.text,"html.parser");urls=[]
    for anchor in soup.select("a[href]"):
        label=clean(anchor.get_text(" ",strip=True))
        if re.search(rf"TheWebConf.?(?:{year})\b",label,re.I) and "proceedings" in label.lower():
            url=urljoin(index.url,anchor["href"])
            if url.startswith("https://www.sigweb.org/toc/") and url not in urls:urls.append(url)
    if not urls:return [],[receipt(index)]
    if len(urls)!=2:raise IncompleteCatalogError(f"SIGWEB {year} needs main and companion volumes; observed {len(urls)}")
    rows=[];receipts=[receipt(index)];seen=set();books={};truncated=False
    for url in urls:
        page=get(url,timeout=90);page.raise_for_status()
        part=_sigweb_rows(page.text,page.url,year)
        if not part:raise IncompleteCatalogError(f"SIGWEB proceedings page has no paper entries: {url}")
        # Recent ACM TOC exports stop at 100 entries without a next-page link.
        # Such a page cannot establish the complete proceedings corpus.
        if len(part)==100:truncated=True
        page_soup=BeautifulSoup(page.content,"html.parser")
        parents={match.group(1) for a in page_soup.select("a[href]")
                 if (match:=re.search(r"/doi/(?:proceedings/)?(10[.]1145/\d+)$",a["href"]))}
        if len(parents)!=1:raise IncompleteCatalogError("SIGWEB volume has no unique proceedings DOI")
        books[next(iter(parents))]={"url":page.url,"title":clean(page_soup.h1.get_text(" ",strip=True)) if page_soup.h1 else ""}
        for row in part:
            doi=row["identifiers"]["doi"]
            if doi in seen:raise IncompleteCatalogError("SIGWEB volumes overlap unexpectedly")
            seen.add(doi);rows.append(row)
        receipts.append({**receipt(page),"catalog_candidate_count":len(part),"status":"partial" if len(part)==100 else "complete",
                         "reason":"truncated_at_100" if len(part)==100 else ""})
    receipts[0].update(catalog_candidate_count=len(rows),catalog_volumes=urls,books=books,complete_catalog=not truncated)
    return (rows if allow_partial or not truncated else []),receipts

def _registered_proceedings(year, books, official_rows):
    """Enumerate the free registry fully; a ranked first page is not a census."""
    cache=METADATA_CACHE_ROOT/"www"/f"registered-{year}.json"
    scope={"year":year,"parents":sorted(books)}
    cached=read_json(cache,{})
    try:fresh=(datetime.now(timezone.utc)-datetime.fromisoformat(cached["snapshot_at"].replace("Z","+00:00"))).total_seconds()<86400
    except (KeyError,ValueError):fresh=False
    if fresh and cached.get("scope")==scope and cached.get("complete"):
        items=cached["items"];proof=cached["proof"]
    else:
        items=[];seen=set();cursor="*";total=None;pages=[]
        while True:
            response=get("https://api.crossref.org/works",params={
                "query.container-title":f"Proceedings of the ACM on Web Conference {year}",
                "filter":f"prefix:10.1145,type:proceedings-article,from-pub-date:{year}-01-01,until-pub-date:{year}-12-31",
                "rows":1000,"cursor":cursor,"select":"DOI,title,author,abstract,container-title,event,published,link"},timeout=90)
            response.raise_for_status();payload=response.json()
            if payload.get("status")!="ok" or payload.get("message-type")!="work-list":
                raise IncompleteCatalogError("Crossref did not return a work list")
            message=payload["message"];page_total=int(message["total-results"])
            if total is not None and total!=page_total:raise IncompleteCatalogError("Crossref total changed during proceedings traversal")
            total=page_total
            for item in message["items"]:
                doi=clean(item.get("DOI")).lower()
                if not doi or doi in seen:raise IncompleteCatalogError("Missing/repeated DOI during proceedings traversal")
                seen.add(doi)
                if doi.rsplit(".",1)[0] in books:items.append(item)
            pages.append({**receipt(response),"count":len(message["items"])})
            if len(seen)==total:break
            if not message["items"] or len(seen)>total or not message.get("next-cursor"):
                raise IncompleteCatalogError("Incomplete Crossref proceedings cursor traversal")
            cursor=message["next-cursor"]
        if not items:raise IncompleteCatalogError("No registered papers matched the official proceedings DOIs")
        proof={"books":books,"registry_query_total":total,"registry_scanned_count":len(seen),"requests":pages,
               "coverage_scope":f"Crossref proceedings-article registrations published in {year}, bound to official SIGWEB parent DOIs; publisher-only/unregistered records may be absent",
               "exhaustion_proof":"crossref_cursor_exhausted_then_exact_proceedings_parent_DOIs_filtered"}
        official_ids={row["identifiers"]["doi"] for row in official_rows}
        if official_ids-{clean(item["DOI"]).lower() for item in items}:
            raise IncompleteCatalogError("Registry traversal omitted papers visible in the official SIGWEB export")
        write_json(cache,{"scope":scope,"snapshot_at":now_iso(),"complete":True,"items":items,"proof":proof})
    by_doi={row["identifiers"]["doi"]:row for row in official_rows}
    registered={clean(item["DOI"]).lower() for item in items}
    if set(by_doi)-registered:raise IncompleteCatalogError("Registry traversal omitted papers visible in the official SIGWEB export")
    rows=[]
    for item in items:
        doi=clean(item["DOI"]).lower();parent=doi.rsplit(".",1)[0];book=books[parent]
        title=clean(BeautifulSoup(" ".join(item.get("title") or []),"html.parser").get_text(" ",strip=True))
        authors=[clean(f"{a.get('given','')} {a.get('family','')}") for a in item.get("author") or []]
        dates=(item.get("published") or {}).get("date-parts") or [[]]
        published="-".join(f"{n:02d}" for n in dates[0][:3]) if len(dates[0])>=3 else ""
        row={"title":title,"abstract":clean(BeautifulSoup(item.get("abstract") or "","html.parser").get_text(" ",strip=True)),
             "authors":authors,"year":year,"published":published,"venue":"WWW","url":f"https://dl.acm.org/doi/{doi}",
             "pdf_url":f"https://dl.acm.org/doi/pdf/{doi}","identifiers":{"doi":doi},"categories":[],
             "metadata":{"proceedings_doi":parent,"official_proceedings_source":book["url"],"registered_container_title":item.get("container-title")}}
        set_track(row,"Companion Proceedings" if "companion" in book["title"].lower() else "Main Proceedings",source="crossref_official_proceedings_DOI")
        if doi in by_doi:
            primary=by_doi[doi]
            row.update(abstract=primary["abstract"],track=primary["track"],categories=primary["categories"])
            row["metadata"].update(primary["metadata"])
        rows.append(row)
    return rows,[{**proof,"catalog_union_unique_candidate_count":len(rows)}]

def fetch_metadata(spec):
    owned=dict(spec,venue_id=ID);year=int(owned["years"][0])
    try:
        pages,page_receipts=_sigweb_proceedings(year,allow_partial=True)
    except Exception as exc:
        pages=[];page_receipts=[{"source":"SIGWEB","error_type":type(exc).__name__,"message":str(exc)[:400]}]
    registry=False;complete=None
    if pages and page_receipts[0].get("complete_catalog"):
        complete=lambda _: (pages,page_receipts)
        official=www_official_catalog
    else:
        seeds,seed_receipts=www_official_catalog(year)
        if not seeds and pages and page_receipts[0].get("books"):
            try:
                seeds,seed_receipts=_registered_proceedings(year,page_receipts[0]["books"],pages)
                registry=True
            except Exception as exc:
                seed_receipts.append({"source":"Crossref proceedings","error_type":type(exc).__name__,"message":str(exc)[:400]})
        official=lambda _: (seeds,seed_receipts)
    rows,proof=fetch_acm_venue(
        owned,venue_name="WWW",complete_catalog_fetcher=complete,dblp_template="https://dblp.org/db/conf/www/www{year}.xml",
        count_unique_official_candidates=True,official_catalog_fetcher=official,
        official_route_count=2,official_candidate_count_field="catalog_union_unique_candidate_count",
        official_evidence_kind="crossref_registered_proceedings" if registry else "official_title_pool",
        historical_index_fallback=year in {2021,2022,2023,2024,2025},
        dblp_filename_prefix="www",
        final_proof="registered_or_official_www_proceedings_with_exact_identity_abstract_enrichment",
    )
    if registry:
        proof.update(status="partial",complete_catalog=False,publisher_catalog_complete=False,
                     coverage_scope=seed_receipts[0]["coverage_scope"])
    return rows,proof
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
    metadata_schema=6,metadata_workers=8,pdf_workers=2,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    fulltext_resolver=resolve_acm_paper,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("thewebconf.org",),venue_tokens=("the web conference","webconf"),
    completion_evidence_kinds=("official_title_pool","historical_acm_dblp_proceedings","official_embedded_abstract_proceedings","crossref_registered_proceedings"),
)
