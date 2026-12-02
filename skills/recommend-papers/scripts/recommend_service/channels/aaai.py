from __future__ import annotations
import re
from typing import Any
from urllib.parse import urljoin, urldefrag, urlparse
from bs4 import BeautifulSoup
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError, checkpointed_details, clean, finish, looks_like_title, response, set_track, worker_count
from .shared import explicit_pdf, metadata_authors
from ..http import receipt
ID="aaai"; SOURCE="AAAI Proceedings"
FULLTEXT_IDENTIFIERS=("doi",); FULLTEXT_HOSTS=("ojs.aaai.org",)
FULLTEXT_OFFICIAL_KINDS=("aaai_ojs_pdf",)
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)

def _cache_year_validator(payload,source):
    years=source.get("years") or []; expected=f"{int(years[0]) % 100:02d}" if len(years)==1 else ""
    invalid=[]
    for row in payload.get("papers") or []:
        metadata=row.get("metadata") if isinstance(row,dict) and isinstance(row.get("metadata"),dict) else {}
        label=clean(metadata.get("aaai_issue")); codes={match.group(1) for match in re.finditer(r"\b(?:AAAI|IAAI|EAAI)-(\d{2})\b",label,re.I)}
        if not expected or codes != {expected}:invalid.append(label or clean(row.get("title")))
    return not invalid,{"expected_issue_year":expected,"wrong_issue_year_count":len(invalid),"wrong_issue_year_examples":invalid[:5]}

def _issues(year):
    # The official annual contents page closes the issue set in one request;
    # OJS's paginated archive remains the fallback for older editions.
    annual=f"https://aaai.org/proceeding/aaai-{year-1986}-{year}/"
    declared_issue_count=None
    try:
        r=response(annual,timeout=30); s=BeautifulSoup(r.text,"html.parser")
        total=re.search(r"published in\s+(\d+)\s+consecutive issues",s.get_text(" ",strip=True),re.I)
        declared_issue_count=int(total.group(1)) if total else None
        links={}
        for a in s.select('a[href]'):
            label=clean(a.get_text(" ",strip=True)); url=urldefrag(urljoin(r.url,a['href']))[0]
            if re.search(rf"\b(?:AAAI|IAAI|EAAI)-{year%100:02d}\b",label,re.I) and urlparse(url).hostname=="ojs.aaai.org" and re.fullmatch(r"/index\.php/AAAI/issue/view/\d+/?",urlparse(url).path,re.I):
                links.setdefault(url,label)
        if total and len(links)==int(total.group(1)):
            return [(label,url) for url,label in links.items()],[{**receipt(r),"declared_issue_count":int(total.group(1)),"issue_catalog":"official_annual_contents"}],len(links)
    except Exception:
        pass  # An independently complete OJS archive may still be available.
    archive="https://ojs.aaai.org/index.php/AAAI/issue/archive"; links=[]; receipts=[]; next_url=archive; seen_pages=set(); issue_candidates=0
    while next_url and next_url not in seen_pages:
        if len(seen_pages)>=200: raise RuntimeError("AAAI OJS archive pagination exceeded 200 pages")
        seen_pages.add(next_url); r=response(next_url); receipts.append(receipt(r)); s=BeautifulSoup(r.text,"html.parser"); found=0
        candidates=s.select(".obj_issue_summary"); issue_candidates+=len(candidates)
        for summary in candidates:
            a=summary.select_one("a.title[href]")
            if not a: continue
            label=clean(a.get_text(" ",strip=True)); context=clean(summary.get_text(" ",strip=True))
            short_year=f"{year % 100:02d}"
            label_codes={match.group(1) for match in re.finditer(r"\b(?:AAAI|IAAI|EAAI)-(\d{2})\b",label,re.I)}
            conference_codes=label_codes or {match.group(1) for match in re.finditer(r"\b(?:AAAI|IAAI|EAAI)-(\d{2})\b",context,re.I)}
            if conference_codes and conference_codes != {short_year}:continue
            if not conference_codes and str(year) not in label:continue
            pair=(label,urljoin(r.url,str(a.get("href"))))
            if pair not in links: links.append(pair); found+=1
        if links and not found: break
        next_link=s.select_one("a.next[href]"); next_url=urljoin(r.url,str(next_link.get("href"))) if next_link else ""
    if declared_issue_count is not None and len(links)!=declared_issue_count:
        raise IncompleteCatalogError(f"AAAI {year} annual contents declares {declared_issue_count} issues, archive returned {len(links)}")
    return links,receipts,issue_candidates
def _detail(row):
    r=response(row["url"],timeout=45); s=BeautifulSoup(r.text,"html.parser")
    node=s.select_one(".item.abstract .value, section.item.abstract, #abstract"); row["abstract"]=clean(node.get_text(" ",strip=True) if node else "")
    authors=metadata_authors(s)
    if authors: row["authors"]=authors
    pdf=s.select_one('meta[name="citation_pdf_url"]'); row["pdf_url"]=urljoin(r.url,clean(pdf.get("content"))) if pdf else row.get("pdf_url","")
    doi=s.select_one('meta[name="citation_doi"]')
    if doi: row.setdefault("identifiers",{})["doi"]=clean(doi.get("content"))
    date_node=s.select_one('meta[name="citation_date"], meta[name="DC.Date.created"]')
    date_match=re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})",clean(date_node.get("content")) if date_node else "")
    if date_match and int(date_match.group(1))==int(row.get("year") or 0):
        row["published"]="-".join(date_match.groups())
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)
def fetch_metadata(spec):
    year=int(spec["years"][0]); issues,requests,issue_candidates=_issues(year)
    if not issues:
        error=AuthoritativeEmptyCatalog if issue_candidates else IncompleteCatalogError
        raise error(f"AAAI OJS has no published issue for {year}" if issue_candidates else "AAAI OJS archive exposed no parseable issue links")
    rows=[]; seen=set(); discovered_count=0
    for label,url in issues:
        r=response(url); requests.append(receipt(r)); s=BeautifulSoup(r.text,"html.parser")
        articles=s.select(".obj_article_summary"); discovered_count+=len(articles)
        for article in articles:
            a=article.select_one("h3.title a[href], .title a[href]"); title=clean(a.get_text(" ",strip=True) if a else ""); detail=urljoin(url,str(a.get("href"))) if a else ""
            if not looks_like_title(title) or not detail or detail in seen: continue
            section=article.find_parent("div",class_="section")
            heading=section.select_one("h2") if section else None
            track=clean(heading.get_text(" ",strip=True) if heading else "")
            if not track:
                raise IncompleteCatalogError(f"AAAI {year} article has no official section track: {detail}")
            seen.add(detail); authors_node=article.select_one(".authors"); authors=[clean(value) for value in re.split(r"\s*,\s*",authors_node.get_text(" ",strip=True) if authors_node else "") if clean(value)]
            row={"title":title,"abstract":"","authors":authors,"published":"","year":year,"url":detail,"pdf_url":"","venue":"AAAI","categories":[track],"identifiers":{},"metadata":{"aaai_issue":label,"official_issue_url":url}}
            set_track(row,track,source="aaai_ojs_article_section")
            rows.append(row)
    checkpointed_details(spec,rows,adapter="aaai_ojs_v2",enrich=_detail,workers=worker_count(spec,8))
    return finish(spec,rows,adapter="aaai_ojs_v2",requests=requests,proof="official_aaai_ojs_issues_exhausted_and_all_details_enriched",discovered_count=discovered_count)
def pdf_candidates(paper:dict[str,Any]):
    # OJS can start a PDF promptly but stall during the body transfer. Keep the
    # existing overall acquisition/retry budget, with a longer read allowance
    # for this channel only; its view URL redirects to this same download.
    return [{**row,"timeout_seconds":120} for row in explicit_pdf(paper,"aaai_ojs_pdf",SOURCE)]
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=8,pdf_workers=3,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    metadata_cache_extra_validator=_cache_year_validator,
    owner_hosts=("ojs.aaai.org","aaai.org"),
)
