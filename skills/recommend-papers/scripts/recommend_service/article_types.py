"""Publisher-backed article types; generic registry journal-article is not research evidence."""
from __future__ import annotations
import argparse,json,re,time
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin,urlparse,parse_qs
from bs4 import BeautifulSoup
from filelock import FileLock
from .journal_catalog import JOURNALS
from .http import get,bounded_request_policy,ServiceRequestDeferred
from .storage import WORK_ROOT,now_iso,read_json,write_json,stable_hash

NATURE_SLUGS={"nature":"nature","nature-communications":"ncomms","nature-machine-intelligence":"natmachintell",
              "nature-computational-science":"natcomputsci","nature-methods":"nmeth","nature-biotechnology":"nbt"}
def key(value):return re.sub(r"[^a-z0-9]+","",str(value).casefold())
ACADEMIC={key(x) for x in ["Article","Research Article","Research","Research Paper","Report","Review","Review Article","Review and Perspective",
 "Perspective","Analysis","Brief Communication","Letter","Technical Report","Resource","Methods","Methodology","Protocol","Research Resource",
 "Preprint","Matters Arising","Scientific Correspondence","Registered Report","Systematic Review","Meta-Analysis","Clinical Trial","Randomized Controlled Trial",
 "Observational Study","Comparative Study","Evaluation Study","Validation Study","Case Reports","research-article","review-article"]}
ACADEMIC.update(key(x) for x in ['Research Articles','Reports','Reviews','Review Articles','Perspectives','Policy Article','Policy Articles','Research Resources','Technical Comments'])
ACADEMIC.update(key(x) for x in ['Special Issue Review','Special Issue Reviews','Analytical Review','Analytical Reviews'])
NON_ACADEMIC={key(x) for x in ["News","News Feature","News Focus","News & Views","News in Brief","Nature Briefing","Daily Briefing","Research Briefing",
 "Research Highlight","Research Highlights","Nature Index","Editorial","Comment","Correspondence","Book Review","Obituary","Outlook","World View",
 "Career Feature","Career Column","Futures","Nature Podcast","Podcast","Technology Feature","Technology Review","Journal Club","In Other Journals",
 "This Week in Science","Policy Forum","Letters","Letter to the Editor","Interview","Published Erratum","Author Correction","Publisher Correction",
 "Spotlight","News Explainer","Career News","Nature Careers Podcast","Nature Video","Where I Work","News Q&A","Career Q&A",
 "Patents","People","Q&A","Feature","This Month","Method to Watch","Challenge Accepted","Clinical Briefing","Policy Brief","Arts Review","Career Guide","News & Views Forum","Research Briefings","Addendum",
 "article-commentary","Correction","Retraction","Retraction Notice","Retraction of Publication","Expression of Concern","Editorial Expression of Concern","Erratum"]}
NON_ACADEMIC.update(key(x) for x in ['Books et al.','Expert Voices','Working Life','Careers','Errata'])
NON_ACADEMIC.update(key(x) for x in ['Products & Materials','Association Affairs','Introduction to Special Issue'])
PUBLICATION_NOTICES={key(x) for x in ['Published Erratum','Author Correction','Publisher Correction','Addendum','Correction','Retraction','Retraction Notice','Retraction of Publication','Expression of Concern','Editorial Expression of Concern','Erratum','Errata']}
def is_publication_notice(label):
    value=key(label)
    return value in PUBLICATION_NOTICES or any(value.endswith(x) for x in ('correction','retraction','erratum'))
def classify(label):
    value=key(label)
    if value in NON_ACADEMIC or any(value.endswith(x) for x in ("correction","retraction","erratum")):return "non_academic"
    return "academic" if value in ACADEMIC else "unknown"

def evidence(paper,label,source,origin="publisher"):
    state=classify(label)
    paper["academic_status"]=state;paper["content_type"]=label
    meta=paper.setdefault("metadata",{})
    meta["article_type_evidence"]={"label":label,"source":source,"origin":origin,"doi":(paper.get("identifiers") or {}).get("doi",""),"checked_at":now_iso()}
    meta["is_publication_notice"]=is_publication_notice(label)
    if meta["is_publication_notice"]:meta["publication_notice_type"]=label
    return state

def indexed_type(paper):
    """Specific NLM/JATS types are useful; Journal Article alone remains unknown."""
    meta=paper.get("metadata") or {}
    proof=meta.get("article_type_evidence",{})
    if proof.get("origin") in {"publisher","PMC JATS"}:
        paper['academic_status']=classify(proof.get('label',''))
        meta['is_publication_notice']=is_publication_notice(proof.get('label',''))
        if meta['is_publication_notice']:meta['publication_notice_type']=proof['label']
        return paper['academic_status']
    if meta.get("is_preprint") is True:return evidence(paper,"Preprint",paper.get("url",""),"Europe PMC preprint record")
    types=meta.get("publication_types") or []
    negatives=[x for x in types if key(x) in NON_ACADEMIC and key(x) not in {"comment","correspondence","articlecommentary"}]
    # PubMed Letter does not distinguish research letters from correspondence.
    positives=[x for x in types if key(x) in ACADEMIC and key(x) not in {"article","letter","report"}]
    chosen=next(iter(negatives or positives),None)
    if chosen:return evidence(paper,chosen,paper.get("url", ""),"Europe PMC publication type")
    for update in meta.get("updates") or []:
        if key(update.get("type")) in {"correction","retraction","erratum"}:
            return evidence(paper,update["type"],"https://api.crossref.org/works/"+(paper.get("identifiers") or {}).get("doi",""),"Crossref update relation")
    paper.setdefault("academic_status","unknown");return paper["academic_status"]

def publisher_dois(soup):
    values=set()
    for node in soup.select('meta[name="citation_doi"],meta[name="publication_doi"],meta[name="dc.identifier" i]'):
        value=str(node.get('content') or '').strip().lower().removeprefix('doi:').strip()
        for prefix in ('https://doi.org/','http://doi.org/'):value=value.removeprefix(prefix)
        values.add(value)
    return values

def page_type(paper,soup,url):
    doi=(paper.get("identifiers") or {}).get("doi","").lower()
    observed=publisher_dois(soup)
    if not doi or doi not in observed:raise ValueError("Article type page did not confirm the expected DOI")
    node=soup.select_one('meta[name="citation_article_type"]')
    label=node.get("content","").strip() if node else ""
    if not label:
        node=soup.select_one('.meta-panel__type' if urlparse(url).hostname=='www.science.org' else '.c-article-identifiers__item')
        label=node.get_text(" ",strip=True) if node else ""
    if not label and urlparse(url).hostname=='www.science.org':
        node=soup.select_one('meta[name="dc.type" i]')
        label=node.get('content','').strip() if node else ''
    if label:evidence(paper,label,url)
    return label

def parse_nature_listing(html,url,slug,year):
    soup=BeautifulSoup(html,"html.parser");rows=[]
    for card in soup.select('article'):
        link=card.select_one('a[href^="/articles/"]');kind=card.select_one('[data-test="article.type"]');when=card.select_one('time[datetime]')
        if not link:continue
        if not kind:raise ValueError("Publisher listing card lacks its explicit content type")
        article=urljoin(url,link["href"]);parsed=urlparse(article)
        if parsed.hostname!="www.nature.com" or not re.fullmatch(r"/articles/[^/]+",parsed.path):raise ValueError("Unexpected publisher article locator")
        rows.append({"doi":"10.1038/"+parsed.path.split('/')[-1],"label":kind.get_text(" ",strip=True),"published":when["datetime"][:10] if when else "","url":article})
    if not rows:raise ValueError("Publisher article listing has no parseable cards")
    nxt=next((urljoin(url,a['href']) for a in soup.select('a[href]') if a.get_text(' ',strip=True)=='Next page'),None)
    if nxt:
        p=urlparse(nxt);q=parse_qs(p.query)
        if p.hostname!='www.nature.com' or p.path!=f'/{slug}/articles' or q.get('year')!=[str(year)]:raise ValueError("Publisher pagination changed journal/year")
    return {"rows":rows,"next":nxt,"fetched_at":now_iso()}

def nature_types(papers,source,root=WORK_ROOT,on_classified=None):
    changed=[]
    def apply(item):
        matches=wanted.pop(item['doi'],[])
        for paper in matches:evidence(paper,item['label'],item['url'])
        changed.extend(matches)
    def flush():
        if on_classified and changed:on_classified(changed[:])
        changed.clear()
    wanted={}
    for p in papers:
        if p.get('identifiers',{}).get('doi'):wanted.setdefault(p['identifiers']['doi'].lower(),[]).append(p)
    if not wanted or source not in NATURE_SLUGS:return
    folder=root/'cache/journals'/source/'article-types';folder.mkdir(parents=True,exist_ok=True)
    slug=NATURE_SLUGS[source]
    dates=[p.get('published','')[:10] for p in papers if p.get('published')]
    years=sorted({int(p.get('year') or str(p.get('published'))[:4]) for p in papers if p.get('year') or p.get('published')},reverse=True)
    for year in years:
      with FileLock(str(folder/f'{year}.lock'),timeout=30):
        path=folder/f'{year}.json';cache=read_json(path,{})
        if cache.get('year')!=year or cache.get('source')!=source:cache={"year":year,"source":source,"pages":{}}
        for cached_page in cache['pages'].values():
            for item in cached_page.get('rows',[]):
                apply(item)
        flush()
        if not any(int(p.get('year') or p['published'][:4])==year for matches in wanted.values() for p in matches):continue
        first=f'https://www.nature.com/{slug}/articles?year={year}';url=first;seen=set();pages=0
        earliest=min((d for d in dates if d.startswith(str(year))),default=f'{year}-01-01')
        while url:
            if url in seen:raise ValueError("Repeated publisher article-type page")
            seen.add(url);page=cache['pages'].get(url)
            if not page or (url==first and pages==0):
                with bounded_request_policy(max_attempts=2,max_wait_seconds=30,wall_timeout_seconds=60):response=get(url,timeout=40)
                response.raise_for_status();page=parse_nature_listing(response.content,response.url,slug,year);cache['pages'][url]=page;write_json(path,cache)
            pages+=1
            for item in page['rows']:
                apply(item)
            if pages%20==0:flush();print(json.dumps({"source":source,"year":year,"type_pages":pages,"unmatched":len(wanted)}),flush=True)
            if not any(int(p.get('year') or p['published'][:4])==year for matches in wanted.values() for p in matches):break
            if all(x['published'] for x in page['rows']) and max(x['published'] for x in page['rows'])<earliest:break
            url=page['next']
        flush()
    # Publication dates in a registry can differ from the publisher's list dates.
    for paper in [p for matches in wanted.values() for p in matches]:
        url='https://www.nature.com/articles/'+paper['identifiers']['doi'].split('/',1)[1]
        try:
            with bounded_request_policy(max_attempts=1,max_wait_seconds=5,wall_timeout_seconds=40):response=get(url,timeout=30)
            response.raise_for_status();page_type(paper,BeautifulSoup(response.content,'html.parser'),url)
        except Exception as exc:
            paper.setdefault('metadata',{})['article_type_error']={'type':type(exc).__name__,'message':str(exc)[:200]}
            if type(exc).__name__=='ServiceRequestDeferred':break

def summary(papers):
    counts=Counter(p.get('academic_status','unknown') for p in papers)
    notices=sum(bool(p.get('metadata',{}).get('is_publication_notice')) for p in papers)
    excluded=sum(p.get('academic_status')=='non_academic' and not p.get('metadata',{}).get('is_publication_notice') for p in papers)
    return {"academic_count":counts['academic'],"publication_notice_count":notices,"excluded_non_academic_count":excluded,"unclassified_count":counts['unknown'],"classification_complete":not counts['unknown']}

def science_types(papers,root=WORK_ROOT,on_classified=None):
    """Reuse public TOC evidence; direct DOI pages supply missing types during enrichment."""
    folder=root/'cache/journals/science/article-types';folder.mkdir(parents=True,exist_ok=True)
    cache_path=folder/'issues.json';cache=read_json(cache_path,{'pages':{}})
    wanted={}
    for p in papers:
        doi=p.get('identifiers',{}).get('doi')
        proof=p.get('metadata',{}).get('article_type_evidence',{})
        if doi and proof.get('origin')!='publisher':wanted.setdefault(doi.lower(),[]).append(p)
    def apply(rows):
        changed=[]
        for item in rows:
            if not item.get('label'):continue
            for paper in wanted.pop(item['doi'],[]):
                evidence(paper,item['label'],item['url']);changed.append(paper)
        if changed and on_classified:on_classified(changed)
    for page in cache['pages'].values():apply(page['rows'])
