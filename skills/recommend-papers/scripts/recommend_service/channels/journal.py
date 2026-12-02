from __future__ import annotations
import copy,re
from urllib.parse import urljoin,urlparse
from bs4 import BeautifulSoup
from ..http import get,receipt,bounded_request_policy
from .base import Channel,MetadataPolicy,FullTextPolicy,FullTextCachePolicy
from .fulltext_common import identity_validator
from ..journals import fetch_metadata as fetch_registry_metadata
from ..journal_catalog import JOURNALS
from ..storage import METADATA_CACHE_ROOT,read_json,write_json,stable_hash,now_iso
from datetime import date,datetime,timezone
ID="journal"
def scope(spec):
    journal=spec.get('journal')
    if journal not in JOURNALS:raise ValueError('Use one of the configured journal IDs: '+', '.join(JOURNALS))
    start=date.fromisoformat(spec['start_date']);end=date.fromisoformat(spec['end_date'])
    if start>end or end>datetime.now(timezone.utc).date():raise ValueError('Use an ordered journal date range ending no later than today UTC')
    return {'journal':journal,'start_date':start.isoformat(),'end_date':end.isoformat()}
def metadata_cache_path(spec):
    selected=scope(spec)
    return METADATA_CACHE_ROOT/ID/selected['journal']/(selected['start_date']+'_'+selected['end_date']+'_'+stable_hash(selected)[:12]+'.json')
def validate_cache(payload,spec):
    rows=payload.get('papers');proof=payload.get('receipt') or {}
    valid=isinstance(rows,list) and all(isinstance(p,dict) and p.get('title') and p.get('url') and p.get('identifiers',{}).get('doi') for p in rows)
    dois=[p['identifiers']['doi'] for p in rows] if valid else []
    valid=bool(valid and payload.get('schema_version')==1 and payload.get('scope')==scope(spec)
        and proof.get('exhausted') is True and proof.get('truncated') is False
        and proof.get('exhaustion_proof')=='unique_DOIs_reached_total_results'
        and proof.get('server_total')==len(rows)==len(set(dois)))
    return valid,{'reason':'journal_scope_and_doi_count_match' if valid else 'invalid_journal_cache'}
def fetch_metadata(spec):
    from ..metadata import _cache_fresh
    from ..article_types import summary
    selected=scope(spec);path=metadata_cache_path(spec);payload=read_json(path,{})
    policy=spec.get('_cache_policy','reuse');age=min(float(spec.get('_metadata_cache_max_age_days',1)),1)
    hit=policy in {'reuse','only'} and validate_cache(payload,spec)[0] and (policy=='only' or _cache_fresh(payload,age))
    if not hit:
        if policy=='only':raise FileNotFoundError('No validated journal cache for the requested scope')
        rows,proof=fetch_registry_metadata({**selected,"_cache_policy":policy})
        payload={'schema_version':1,'channel':ID,'scope':selected,'fetched_at':now_iso(),'papers':rows,'receipt':proof}
        if not validate_cache(payload,spec)[0]:raise RuntimeError('Journal registry did not establish complete DOI coverage')
        write_json(path,payload)
    rows=payload['papers'];counts=summary(rows)
    # Keep unknown types and publication notices visible; neither is scientific endorsement.
    scholarly=[p for p in rows if p.get('academic_status') in {'academic','unknown'} or (p.get('metadata') or {}).get('is_publication_notice') is True]
    return scholarly,{**payload['receipt'],**counts,'status':'complete',
        'raw_count':len(rows),'count':len(scholarly),'cache_path':str(path),'cache_status':'hit' if hit else 'miss',
        'snapshot_as_of':payload['fetched_at']}
ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title")
HOSTS=("nature.com","science.org")
def resolve_paper(paper):
    paper=copy.deepcopy(paper)
    paper["title"]=BeautifulSoup(re.sub(r"\s+(?=<(?:sub|sup)\b)","",paper.get("title") or "",flags=re.I),"html.parser").get_text("",strip=False).strip()
    doi=(paper.get("identifiers") or {}).get("doi","").lower()
    meta=paper.setdefault("metadata",{});source=meta.get("journal_source","")
    if not doi or not (source.startswith("nature") or source=="science"):return paper
    url="https://www.nature.com/articles/"+doi.split("/",1)[1] if source.startswith("nature") else "https://www.science.org/doi/"+doi
    try:
        with bounded_request_policy(max_attempts=1,max_wait_seconds=10,wall_timeout_seconds=45):
            response=get(url,timeout=30)
        response.raise_for_status();soup=BeautifulSoup(response.content,"html.parser")
        from ..article_types import publisher_dois
        observed=publisher_dois(soup)
        if doi not in observed:raise ValueError("Publisher landing page did not confirm the requested DOI")
        urls=[]
        for node in soup.select('a[href]'):
            if " ".join(node.get_text(" ",strip=True).casefold().split())!="download pdf":continue
            link=urljoin(response.url,node["href"]);parsed=urlparse(link)
            if parsed.scheme!="https" or parsed.hostname!=urlparse(response.url).hostname:continue
            if source.startswith("nature"):
                if not re.fullmatch(r"/articles/"+re.escape(doi.split("/",1)[1])+r"(?:_reference)?[.]pdf",parsed.path):continue
            elif parsed.path!="/doi/pdf/"+doi:continue
            urls.append(link)
        if urls:
            meta["pdf_candidates"]=list(dict.fromkeys([*urls,*(meta.get("pdf_candidates") or []),paper.get("pdf_url")]))
            paper["pdf_url"]=urls[0]
        meta["publisher_pdf_links"]={"doi_verified":True,"links":urls,**receipt(response)}
    except Exception as exc:
        from ..http import redact_message
        meta["publisher_pdf_links"]={"url":url,"error_type":type(exc).__name__,"message":redact_message(exc)[:300]}
    if (paper.get("identifiers") or {}).get("pmcid"):
        from ..pmc_cloud import enrich
        paper=enrich(paper)
    return paper


def candidates(paper):
    urls=[paper.get("pdf_url"),*((paper.get("metadata") or {}).get("pdf_candidates") or [])]
    from ..pmc_cloud import pdf_candidates,WEBSITE_HOSTS
    return ([{"url":u,"kind":"journal_official_pdf","identity_evidence":{"type":"metadata_locator","url":u}} for u in dict.fromkeys(urls) if u and u.startswith("https://") and urlparse(u).hostname not in WEBSITE_HOSTS]
            +pdf_candidates(paper,"journal_pmc_cloud_pdf"))
validator=identity_validator(ID,identifiers=("doi","pmcid"),official_hosts=HOSTS,official_candidate_kinds=("journal_official_pdf","journal_pmc_cloud_pdf"),fallback_routes=ROUTES)
def validate(paper,text,attempt,baseline):
    if attempt.get("kind")=="journal_pmc_cloud_pdf":
        from ..pmc_cloud import validate_pdf_identity
        accepted,proof=validate_pdf_identity(paper,text,attempt,baseline)
        return accepted,{"channel":ID,**proof}
    # Crossref/Europe PMC's exact DOI-bound locators may include a repository host.
    if attempt.get("kind") in {"journal_official_pdf","journal_pmc_cloud_pdf"} and attempt.get("requested_url",attempt.get("url")) in {r["url"] for r in candidates(paper)}:
        import re
        doi=(paper.get("identifiers") or {}).get("doi","").lower()
        tokens=[x.rstrip(".,;)") for x in re.findall(r"10\.\d{4,9}/[^\s<>\"]+",text[:16000].lower())]
        doi_match=bool(doi and (doi in tokens or doi in re.sub(r"\s+","",text[:16000].lower())))
        from ..fulltext import _best_full_text_title
        _,title_similarity,_=_best_full_text_title(paper,text)
        # Large consortium papers may put authors after the abstract or at the
        # end. An exact front-matter DOI plus the title still binds the paper.
        # Editorial/highlight PDFs can omit a printed DOI. In that case require
        # the DOI-verified publisher page's declared main PDF, unchanged through
        # redirects, as well as strong front-title and baseline author evidence.
        meta=paper.get("metadata") or {};source=meta.get("journal_source","")
        page=("https://www.nature.com/articles/"+doi.split("/",1)[1] if doi.startswith("10.1038/") and source.startswith("nature")
              else "https://www.science.org/doi/"+doi if doi.startswith("10.1126/") and source=="science" else "")
        declared=meta.get("publisher_pdf_links") or {}
        allowed=({page+".pdf",page+"_reference.pdf"} if source.startswith("nature") else {"https://www.science.org/doi/pdf/"+doi}) if page else set()
        requested=attempt.get("requested_url",attempt.get("url"));final=attempt.get("url")
        publisher_bound=bool(page and declared.get("doi_verified") is True and declared.get("url")==page
                             and requested in allowed and final in allowed
                             and requested in declared.get("links",[]) and final in declared.get("links",[]))
        accepted=bool((doi_match and (baseline or title_similarity>=0.92))
                      or (publisher_bound and baseline and title_similarity>=0.92))
        return accepted,{"channel":ID,"doi_bound_locator":True,"front_matter_doi_match":doi_match,
                         "publisher_declared_doi_bound_pdf":publisher_bound,
                         "front_matter_title_similarity":title_similarity,"baseline_title_author_ok":baseline,"accepted":accepted}
    return validator(paper,text,attempt,baseline)
def validate_pdf_layout(paper,path):
    """Confirm publisher-bound short articles whose columns extract out of order."""
    from collections import Counter
    import unicodedata
    import pymupdf as fitz
    from ..fulltext import _title_similarity
    def normalized(value):
        return " ".join(re.findall(r"[^\W_]+",unicodedata.normalize("NFKC",value).casefold()))
    with fitz.open(path) as doc:
        for number in range(min(2,len(doc))):
            page=doc[number];groups=[];sizes=Counter()
            for block in page.get_text("dict")["blocks"]:
                block_groups={}
                for line in block.get("lines",[]):
                    for span in line["spans"]:
                        size=round(span["size"],1);sizes[size]+=len(span["text"])
                        block_groups.setdefault(size,[]).append(span["text"])
                groups.extend((size," ".join(parts)) for size,parts in block_groups.items())
            if not sizes:continue
            body_size=sizes.most_common(1)[0][0]
            page_text=normalized(page.get_text("text"))
            authors=[normalized(" ".join(reversed(str(a).split(",",1)))) for a in paper.get("authors") or []]
            authors_ok=not authors or any(a and (" "+a+" ") in (" "+page_text+" ") for a in authors)
            for size,title in groups:
                if size>body_size*1.2 and _title_similarity(paper.get("title"),title)==1.0 and authors_ok:
                    return {"accepted":True,"page":number+1,"title":title,"heading_font_size":size,
                            "body_font_size":body_size,"full_author_name_match":bool(authors),"author_check_applicable":bool(authors)}
    return {"accepted":False}


def validate_pdf_citation_page(paper,path,attempt):
    """Some publishers put the article's DOI on an appended citation page."""
    import pymupdf as fitz
    from ..fulltext import _identity_ok,_best_full_text_title
    doi=(paper.get("identifiers") or {}).get("doi","").lower()
    source=(paper.get("metadata") or {}).get("journal_source","")
    if source=="science" and doi.startswith("10.1126/"):
        urls={"https://www.science.org/doi/pdf/"+doi}
    elif source.startswith("nature") and doi.startswith("10.1038/"):
        base="https://www.nature.com/articles/"+doi.split("/",1)[1]
        urls={base+".pdf",base+"_reference.pdf"}
    else:return {"accepted":False}
    for key in ("requested_url","url"):
        parsed=urlparse(attempt.get(key) or "")
        if parsed._replace(query="",fragment="").geturl() not in urls:return {"accepted":False}
    with fitz.open(path) as doc:
        if len(doc)<2:return {"accepted":False}
        front=doc[0].get_text("text");last=doc[-1].get_text("text")
        tokens={x.rstrip(".,;)") for x in re.findall(r'10\.\d{4,9}/[^\s<>"]+',last[:2000].lower())}
        similarity=_best_full_text_title(paper,front)[1]
        accepted=bool(doi in tokens and similarity>=0.92 and _identity_ok(paper,front) and _identity_ok(paper,last))
        return {"accepted":accepted,"page":len(doc),"doi_match":doi in tokens,
                "front_matter_title_similarity":similarity,"citation_page_identity_ok":_identity_ok(paper,last)}


def identity(paper):return {"channel":ID,"doi":paper["identifiers"]["doi"].lower()}
CHANNEL=Channel(id=ID,kind="journal",official_source="Crossref + Europe PMC",
 paper_matcher=lambda p:p.get("channel")==ID,
 metadata=MetadataPolicy(fetcher=fetch_metadata,schema=1,workers=1,cache_validator=validate_cache,cache_path=metadata_cache_path,required_fields=("title","url","identifiers.doi")),
 fulltext=FullTextPolicy(workers=2,candidates=candidates,identity_validator=validate,html_policy=lambda p,u:(False,"PDF acquisition only"),official_candidate_kinds=("journal_official_pdf","journal_pmc_cloud_pdf"),fallback_routes=ROUTES,allow_pmc_xml=False,resolve_paper=resolve_paper),
 fulltext_cache=FullTextCachePolicy(schema=1,identity_builder=identity,alias_builder=lambda p:["channel:journal|doi:"+identity(p)["doi"]],matcher=lambda p,c:identity(p)==identity(c)))
