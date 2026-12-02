"""Free DOI-registry census with optional Europe PMC abstract/OA enrichment."""
from __future__ import annotations
from datetime import date
import re
import unicodedata
from .article_types import indexed_type,nature_types,page_type,publisher_dois,summary as type_summary
from bs4 import BeautifulSoup
from .journal_catalog import JOURNALS
from .http import get, receipt
from .storage import now_iso,read_json,write_json,DATA_ROOT
from .metadata import clean, normalize
def _publication_dates(item):
    observations=[]
    for kind in ("published-online","published","published-print","issued"):
        parts=((item.get(kind) or {}).get("date-parts") or [[]])[0]
        try:
            if not parts or len(parts)>3:continue
            values=[int(x) for x in parts]
            date(values[0],values[1] if len(values)>1 else 1,values[2] if len(values)>2 else 1)
        except (TypeError,ValueError):continue
        observations.append({"kind":kind,"value":"-".join(f"{v:04d}" if i==0 else f"{v:02d}" for i,v in enumerate(values)),
                             "precision":("year","month","day")[len(values)-1],"source":"Crossref"})
    return observations


def _crossref_search(params):
    from .http import bounded_request_policy

    with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=35):
        response = get("https://api.crossref.org/works", params=params, timeout=25)
        response.raise_for_status()
    return response.url, response.json()["message"]


def _crossref_authors(item):
    names = []
    for author in item.get("author") or []:
        name = clean(" ".join(str(author.get(key) or "") for key in ("given", "family"))) or clean(author.get("name"))
        if name:
            names.append(name)
    return names


def crossref_topic(query, start, end, limit, abstracts=False, cursor="*"):
    """Read one relevance-ranked page; return the registry's own continuation."""
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("The start date must be on or before the end date")
    fields = "DOI,title,author,type,container-title,published,published-online,published-print,issued"
    url, result = _crossref_search({"query.bibliographic": query,
                                    "filter": f"from-pub-date:{start},until-pub-date:{end}", "rows": limit,
                                    "select": fields + (",abstract" if abstracts else ""),
                                    "sort": "score", "order": "desc", "cursor": cursor})
    candidates = []
    for item in result["items"]:
        title = clean(BeautifulSoup(" ".join(item.get("title") or []), "html.parser").get_text())
        doi = clean(item.get("DOI"))
        if not title or not re.fullmatch(r"10\.\d{4,9}/\S+", doi, re.I):
            continue
        row = {"title": title, "authors": _crossref_authors(item), "url": "https://doi.org/" + doi, "type": item.get("type"),
               "venue": "; ".join(item.get("container-title") or []), "dates": _publication_dates(item)}
        if abstracts:
            row["abstract"] = clean(BeautifulSoup(item.get("abstract") or "", "html.parser").get_text(" ", strip=True))
        candidates.append(row)
    return {"status": "ok", "source": "crossref", "query": query, "request_url": url, "snapshot_as_of": now_iso(),
            "coverage_scope": "one relevance-ranked page of publisher deposits within the publication-date filter",
            "next_cursor": result.get("next-cursor") if len(result["items"]) == limit else None,
            "registry_total": result["total-results"], "returned": len(result["items"]),
            **({"missing_abstract_count": sum(not row["abstract"] for row in candidates)} if abstracts else {}),
            "shown": len(candidates), "candidates": candidates}


def publication_lookup(title, authors):
    """Check a known title and author names against publisher deposits in Crossref."""

    def words(text):
        return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", clean(text)).casefold()))

    expected_title = words(title)
    expected_authors = {words(name) for name in authors if words(name)}
    if not expected_title or not expected_authors:
        raise ValueError("Supply the paper title and at least one known author")
    url, result = _crossref_search({"query.bibliographic": f"{title} {authors[0]}", "rows": 5})
    items = result["items"]
    matches, leads = [], []
    for item in items:
        if item.get("type") not in {"journal-article", "proceedings-article", "book-chapter"}:
            continue
        doi = clean(item.get("DOI")).lower()
        venue = "; ".join(item.get("container-title") or [])
        if (not re.fullmatch(r"10\.\d{4,9}/\S+", doi) or not venue
                or doi.startswith(("10.48550/arxiv.", "10.2139/ssrn."))
                or (item.get("relation") or {}).get("is-preprint-of")):
            continue
        registered_title = clean(BeautifulSoup(" ".join(item.get("title") or []), "html.parser").get_text())
        names = _crossref_authors(item)
        observed_authors = {words(name) for name in names}
        same_title = words(registered_title) == expected_title
        matched_authors = expected_authors & observed_authors
        if not same_title and not matched_authors:
            continue
        record = {"title": registered_title, "authors": names, "type": item["type"], "venue": venue,
                  "doi": doi, "url": "https://doi.org/" + doi, "dates": _publication_dates(item)}
        if same_title and matched_authors == expected_authors:
            matches.append(record)
        else:
            leads.append({**record, "title_matches": same_title,
                          "matched_authors": [name for name in names if words(name) in matched_authors]})
    return {"status": "ok", "source": url, "records_checked": len(items),
            "matching_registrations": matches, "candidates_to_verify": leads}


def _row(item, source):
    doi=str(item.get("DOI") or "").lower()
    authors=_crossref_authors(item)
    links=item.get("link") or []
    pdfs=[x["URL"] for x in links if x.get("content-type")=="application/pdf" and x.get("URL","").startswith("https://")]
    if source.startswith("nature") and doi.startswith("10.1038/"):
        pdfs.insert(0,"https://www.nature.com/articles/"+doi.split("/",1)[1]+".pdf")
    elif source=="science":
        pdfs.insert(0,"https://www.science.org/doi/pdf/"+doi)
    dates=_publication_dates(item);published=dates[0]['value'] if dates else ''
    for observation in dates:observation['source']='https://api.crossref.org/works/'+doi
    year=int(published[:4]) if published else None
    return normalize({"channel":"journal","title":BeautifulSoup(re.sub(r"\s+(?=<(?:sub|sup)\b)",""," ".join(item.get("title") or []),flags=re.I),"html.parser").get_text("",strip=False).strip(),
        "abstract":BeautifulSoup(item.get("abstract") or "","html.parser").get_text(" ",strip=True),
        "authors":authors,"published":published,"published_precision":dates[0]['precision'] if dates else 'unknown',
        "published_date_type":dates[0]['kind'] if dates else 'unknown',"year":year,"venue":JOURNALS[source]["title"] if source in JOURNALS else "; ".join(item.get("container-title") or []),
        "url":"https://doi.org/"+doi,"pdf_url":next(iter(pdfs),""),
        "identifiers":{"doi":doi},
        "metadata":{"journal_source":source,"issn":item.get("ISSN"),"pdf_candidates":pdfs,"publication_type":item.get("type"),
                    "full_text_links":links,"license":item.get("license") or [],"relations":item.get("relation") or {},
                    "updates":item.get("update-to") or [],"abstract_source":"Crossref" if item.get("abstract") else "missing",
                    "publication_dates":dates,
                    "published_dates":{k:item[k] for k in ("published","published-online","published-print","issued") if k in item}}},
        "journal")
def fetch_metadata(spec):
    source=spec["journal"];journal=JOURNALS[source]
    check=get("https://api.crossref.org/journals/"+journal["issn"]);check.raise_for_status()
    description=check.json()
    description=description.get("message") if description.get("status")=="ok" else {}
    if not isinstance(description,dict) or journal["issn"] not in description.get("ISSN",[]):
        raise RuntimeError("Crossref journal directory did not confirm the requested ISSN.")
    # Crossref can merge ISSNs under the wrong directory title. Every article
    # must still independently match both the configured journal and its ISSNs.
    directory_title=description.get("title","")
    url="https://api.crossref.org/journals/"+journal["issn"]+"/works"
    filters=f"from-pub-date:{spec['start_date']},until-pub-date:{spec['end_date']},type:journal-article"
    fields="DOI,title,author,abstract,published,published-online,published-print,issued,container-title,ISSN,link,license,relation,update-to,type"
    rows=[];seen=set();cursor="*";total=None;requests=[]
    while True:
        response=get(url,params={"filter":filters,"rows":1000,"cursor":cursor,"select":fields},timeout=90)
        response.raise_for_status();data=response.json()
        if data.get("status")!="ok" or data.get("message-type")!="work-list":raise RuntimeError("Crossref application error")
        message=data["message"];page_total=int(message["total-results"])
        if total is not None and total!=page_total:raise RuntimeError("Crossref total changed during pagination; resume with a fresh snapshot")
        total=page_total;items=message["items"]
        for item in items:
            doi=str(item.get("DOI") or "").lower()
            if not doi or doi in seen:raise RuntimeError("Missing or repeated DOI in journal pagination")
            if not set(item.get("ISSN") or []) & set(journal["issns"]):raise RuntimeError("Journal ISSN identity mismatch")
            titles={" ".join(str(t).split()).casefold() for t in item.get("container-title") or []}
            if journal["title"].casefold() not in titles:raise RuntimeError("Article container title does not match the requested journal")
            seen.add(doi);rows.append(_row(item,source))
        requests.append({**receipt(response),"count":len(items)})
        if len(rows)==total:break
        if not items or len(rows)>total or not message.get("next-cursor"):raise RuntimeError("Incomplete Crossref cursor traversal")
        cursor=message["next-cursor"]
    enrichment={"status":"not_attempted"}
    try:
        from .channels.europepmc import fetch_metadata as epmc
        query=" OR ".join(f'ISSN:"{x}"' for x in journal["issns"])
        matches,proof=epmc({"query":query,"start_date":spec["start_date"],"end_date":spec["end_date"],"_cache_policy":spec.get("_cache_policy","reuse")})
        by_doi={(p.get("identifiers") or {}).get("doi"):p for p in matches}
        filled=0
        for row in rows:
            match=by_doi.get(row["identifiers"]["doi"])
            if not match:continue
            if not row["abstract"] and match.get("abstract"):
                row["abstract"]=match["abstract"];row["metadata"]["abstract_source"]="Europe PMC";filled+=1
            row["identifiers"].update({k:v for k,v in match["identifiers"].items() if v})
            row["metadata"]["publication_types"]=match["metadata"].get("publication_types") or []
            candidates=row["metadata"]["pdf_candidates"]
            if match.get("pdf_url"):candidates.append(match["pdf_url"])
            row["metadata"]["full_text_urls"]=match["metadata"].get("full_text_urls") or []
            # These indexed facts are safety/identity evidence even when the
            # publisher row already has an abstract and a more precise date.
            for field in ('is_retracted','corrections','versions','related_versions','author_affiliations'):
                if field in match['metadata']:row['metadata'][field]=match['metadata'][field]
            row['metadata'].setdefault('publication_dates',[]).extend(match['metadata'].get('publication_dates') or [])
        enrichment={"status":"complete","matched_dois":sum(p["identifiers"]["doi"] in by_doi for p in rows),"abstracts_filled":filled,"indexed_count":len(matches)}
    except Exception as exc:enrichment={"status":"unavailable","error_type":type(exc).__name__,"message":str(exc)[:400]}
    for row in rows:indexed_type(row)
    type_error=None
    try:nature_types(rows,source)
    except Exception as exc:type_error={"type":type(exc).__name__,"message":str(exc)[:300]}
    if source=='science':
        from .article_types import science_types
        science_types(rows)
        from .pmc_cloud import enrich
        rows=[enrich(row,classify_xml=True) if row.get('academic_status')=='unknown' and row.get('identifiers',{}).get('pmcid') else row for row in rows]
    publisher=_publisher_abstracts(rows,source)
    return rows,{"status":"complete","complete_catalog":True,"exhausted":True,"truncated":False,
        "channel":"journal","journal":source,"crossref_directory_title":directory_title,"article_journal_identity_verified":True,"count":len(rows),"server_total":total,"snapshot_as_of":now_iso(),
        "coverage_scope":"Crossref registered journal-article DOI snapshot; not a guarantee of all publisher content",
        "exhaustion_proof":"unique_DOIs_reached_total_results","requests":requests,
        "academic_classification":type_summary(rows),"article_type_error":type_error,
        "missing_abstract_count":sum(not x["abstract"] for x in rows),"enrichment":enrichment,"publisher_abstracts":publisher}

def _publisher_abstracts(rows, source):
    """Attempt public publisher abstracts; never substitute a teaser for an abstract."""
    import json,re
    from .channels.runtime import abstract_is_real
    stats={"attempted":0,"filled":0,"unresolved":0,"stopped_reason":""}
    failures=0
    for row in rows:
        if row.get("academic_status")=="non_academic":continue
        if abstract_is_real(row.get("abstract")) and row.get("academic_status")!="unknown":continue
        doi=row["identifiers"]["doi"]
        url="https://www.nature.com/articles/"+doi.split("/",1)[1] if source.startswith("nature") else "https://www.science.org/doi/"+doi
        stats["attempted"]+=1
        try:
            response=get(url,timeout=30);response.raise_for_status()
            soup=BeautifulSoup(response.content,"html.parser")
            observed=publisher_dois(soup)
            if doi not in observed and doi not in str(soup.select('script[type="application/ld+json"]')).lower():
                raise ValueError("Publisher response does not establish the expected DOI")
            page_type(row,soup,url)
            if row.get("academic_status")=="non_academic":continue
            if abstract_is_real(row.get("abstract")):continue
            text=""
            for selector in ("#Abs1-content",'section[data-title="Abstract"]',"section#Abs1","#abstracts",".abstractSection"):
                node=soup.select_one(selector)
                if node:
                    text=node.get_text(" ",strip=True);text=re.sub(r"^Abstract\s*","",text)
                    if abstract_is_real(text):break
            if not abstract_is_real(text):
                for node in soup.select('script[type="application/ld+json"]'):
                    try:payload=json.loads(node.string or node.get_text())
                    except ValueError:continue
                    for item in payload if isinstance(payload,list) else [payload]:
                        if isinstance(item,dict) and abstract_is_real(item.get("abstract")):
                            text=item["abstract"];break
            if abstract_is_real(text):
                row["abstract"]=text;row["metadata"].update(abstract_source=url,abstract_status="publisher_abstract");stats["filled"]+=1
            else:
                row["metadata"]["abstract_status"]="not_found_on_verified_publisher_page";stats["unresolved"]+=1
            failures=0
        except Exception as exc:
            failures+=1;stats["unresolved"]+=1
            row["metadata"]["abstract_status"]="publisher_unavailable"
            row["metadata"]["abstract_error"]={"type":type(exc).__name__,"message":str(exc)[:200]}
            if type(exc).__name__=="ServiceRequestDeferred" or failures>=3:
                stats["stopped_reason"]=str(exc)[:300];break
    return stats
