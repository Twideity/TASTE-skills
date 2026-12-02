from __future__ import annotations
import re
import requests
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from bs4 import BeautifulSoup
from .base import PRESENTATION_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import IncompleteCatalogError, abstract_is_real, catalog_response, checkpointed_details, clean, finish, response, set_presentation_type, set_track, worker_count
from .shared import explicit_pdf, metadata_authors, official_pdf_abstract
from ..http import receipt
ID="icml"; SOURCE="ICML / PMLR / OpenReview"
FULLTEXT_IDENTIFIERS=("doi","openreview_id")
FULLTEXT_HOSTS=("proceedings.mlr.press","pmlr.press","icml.cc","openreview.net","raw.githubusercontent.com")
FULLTEXT_OFFICIAL_KINDS=("icml_official_pdf","icml_pmlr_pdf","icml_pmlr_raw_pdf")
REQUIRED_METADATA_FIELDS=(*PRESENTATION_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title","chatpaper_openreview","openreview_authenticated")
_validate_identity=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,fallback_routes=FULLTEXT_FALLBACK_ROUTES)

def _title_key(value):return re.sub(r"[^a-z0-9]+"," ",clean(value).lower()).strip()
def _url_key(value):return urlparse(clean(value)).path.rstrip("/").lower()
def _track_from_source(source_url):
    source=clean(source_url)
    parsed=urlparse(source)
    group=unquote((parse_qs(parsed.query).get("id") or [""])[0])
    if group:
        token=group.rsplit("/",1)[-1]
        return {"Conference":"Conference","Position_Paper_Track":"Position Paper Track"}.get(token,clean(token.replace("_"," ")))
    if source.upper().startswith("TMLR-"):return "TMLR"
    if source.upper().startswith("ANN-STATS-"):return "ANN-STATS"
    if re.fullmatch(r"https?://cmt3\.research\.microsoft\.com/api/odata/icml\d+/?",source,re.I):return "Conference"
    match=re.search(r"/JmlrOrg/(v\d+)$",source,re.I)
    if match:return f"JMLR {match.group(1)}"
    return ""

def _official_events(year,list_url):
    events_url=f"https://icml.cc/static/virtual/data/icml-{year}-orals-posters.json"
    events_response=catalog_response(events_url,label="ICML presentation metadata",year=year,timeout=120)
    payload=events_response.json(); events=payload.get("results") if isinstance(payload,dict) else None
    if not isinstance(events,list) or not events:
        raise IncompleteCatalogError(f"ICML {year} official presentation JSON has no results")
    poster_path=re.compile(rf"/virtual/{year}/poster/[^/]+",re.I)
    poster_events=[]
    for raw_item in events:
        if not isinstance(raw_item,dict):continue
        item=dict(raw_item)
        event_type=clean(item.get("event_type") or item.get("eventtype")).lower()
        virtualsite_url=clean(item.get("virtualsite_url"))
        if year==2021 and not virtualsite_url and event_type=="poster" and clean(item.get("id")):
            virtualsite_url=f"/virtual/{year}/poster/{item['id']}"
            item["virtualsite_url"]=virtualsite_url
        if poster_path.fullmatch(_url_key(urljoin(list_url,virtualsite_url))):poster_events.append(item)
    if not poster_events:
        raise IncompleteCatalogError(f"ICML {year} official presentation JSON has no poster-base events")
    by_id={str(item.get("id")):item for item in poster_events if clean(item.get("id"))}
    by_url={_url_key(urljoin(list_url,clean(item.get("virtualsite_url")))):item for item in poster_events if clean(item.get("virtualsite_url"))}
    by_title={}
    for item in poster_events:
        by_title.setdefault(_title_key(item.get("name")),[]).append(item)
    def presentation_type(item):
        value=clean(f"{item.get('event_type') or item.get('eventtype')} {item.get('decision')}").lower()
        if "oral" in value:return "oral"
        if "spotlight" in value or "highlight" in value:return "spotlight"
        return "poster"
    presentations={str(item.get("id")):presentation_type(item) for item in poster_events if clean(item.get("id"))}
    presentation_sources={str(item.get("id")):"icml_official_poster_base_event" for item in poster_events if clean(item.get("id"))}
    rank={"poster":1,"spotlight":2,"oral":3}; unmapped=[]
    for item in events:
        if not isinstance(item,dict):continue
        item_id=str(item.get("id"))
        if item_id in by_id:continue
        event_type=clean(item.get("event_type") or item.get("eventtype")).lower()
        presentation="oral" if "oral" in event_type else "spotlight" if "spotlight" in event_type or "highlight" in event_type else ""
        if not presentation:continue
        if re.fullmatch(rf"/virtual/{year}/workshop/[^/]+",_url_key(item.get("virtualsite_url"))):
            continue
        matches=[str(value) for value in item.get("related_events_ids") or [] if str(value) in by_id]
        if not matches:
            candidates=by_title.get(_title_key(item.get("name"))) or []
            matches=[str(candidates[0].get("id"))] if len(candidates)==1 else []
        if len(matches)!=1:
            unmapped.append(clean(item.get("name")) or str(item.get("id")))
            continue
        event_id=matches[0]
        if rank[presentation]>rank[presentations[event_id]]:
            presentations[event_id]=presentation
            presentation_sources[event_id]="icml_official_related_event"
    if unmapped:
        raise IncompleteCatalogError(
            f"ICML {year} oral/spotlight events do not map to one poster-base paper: "
            f"count={len(unmapped)}, examples={unmapped[:5]}"
        )
    return poster_events,by_url,by_title,presentations,presentation_sources,receipt(events_response)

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

def is_presentation_asset(url):
    parsed = urlparse(clean(url))
    return (parsed.hostname in {"icml.cc", "www.icml.cc"}
            and bool(re.search(r"^/media/(?:[^/]+/)*(?:slides?|posters?|posterpdfs|slidepdfs)(?:/|$)",
                               unquote(parsed.path), re.I)))


def validate_fulltext_identity(paper, text, attempt, baseline_ok):
    if any(is_presentation_asset(attempt.get(key)) for key in ("requested_url", "url")):
        return False, {"channel": ID, "accepted": False, "reason": "icml_presentation_asset"}
    expected_note = (paper.get("identifiers") or {}).get("openreview_id")
    if expected_note:
        for key in ("requested_url", "url"):
            parsed = urlparse(clean(attempt.get(key)))
            if parsed.hostname == "openreview.net" and any(note != expected_note for note in parse_qs(parsed.query).get("id", [])):
                return False, {"channel": ID, "accepted": False, "reason": "openreview_pdf_identity_mismatch"}
    return _validate_identity(paper, text, attempt, baseline_ok)


def _pmlr_record(url):
    parsed = urlparse(clean(url))
    if parsed.hostname == "proceedings.mlr.press":
        return re.fullmatch(r"/(v\d+)/([A-Za-z0-9_.-]+)(?:\.html|/\2\.pdf)", parsed.path)
    return None


def _paper_pdf(url):
    url = clean(url)
    record = _pmlr_record(url)
    if record:
        volume, pid = record.groups()
        return f"https://proceedings.mlr.press/{volume}/{pid}/{pid}.pdf"
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or is_presentation_asset(url):
        return ""
    if parsed.hostname == "openreview.net" and parsed.path in {"/forum", "/pdf"}:
        ids = parse_qs(parsed.query).get("id", [])
        if len(ids) == 1 and re.fullmatch(r"[A-Za-z0-9_-]+", ids[0]):
            return f"https://openreview.net/pdf?id={ids[0]}"
    if unquote(parsed.path).lower().endswith(".pdf"):
        return parsed._replace(scheme="https").geturl() if parsed.hostname == "proceedings.mlr.press" else url
    return ""


def clean_paper_links(paper):
    """Repair legacy ICML records in memory while retaining the presentation URL."""
    metadata = paper.get("metadata") or {}
    locations = [paper.get("pdf_url"), metadata.get("pdf_url"), metadata.get("official_paper_pdf_url")]
    assets = [url for url in locations if is_presentation_asset(url)]
    if not assets:
        current = clean(paper.get("pdf_url"))
        if current and _pmlr_record(current) and urlparse(current).path.endswith(".html"):
            return {**paper, "pdf_url": _paper_pdf(current)}
        return paper
    metadata = dict(metadata)
    metadata["presentation_asset_urls"] = list(dict.fromkeys([*(metadata.get("presentation_asset_urls") or []), *assets]))
    for key in ("pdf_url", "official_paper_pdf_url"):
        if is_presentation_asset(metadata.get(key)):
            metadata[key] = ""
    replacement = next((pdf for url in locations if (pdf := _paper_pdf(url))), "")
    paper_url = metadata.get("official_paper_url")
    if not replacement and paper_url:
        replacement = _paper_pdf(paper_url)
    note_id = (paper.get("identifiers") or {}).get("openreview_id")
    if not replacement and note_id and re.fullmatch(r"[A-Za-z0-9_-]+", note_id):
        replacement = f"https://openreview.net/pdf?id={note_id}"
    return {**paper, "pdf_url": replacement, "metadata": metadata}


def _detail_pdf(soup, base):
    meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
    if meta and meta.get("content"):
        pdf = _paper_pdf(urljoin(base, meta["content"]))
        if pdf:
            return pdf
    for a in soup.find_all("a", href=True):
        labels = {clean(label).casefold() for label in (a.get("title"), a.get_text(" ", strip=True))}
        if labels & {"slide", "slides", "poster"} or not labels & {"pdf", "paper", "paper pdf", "download pdf"}:
            continue
        pdf = _paper_pdf(urljoin(base, a["href"]))
        if pdf:
            return pdf
    return ""


def resolve_paper(paper):
    row = clean_paper_links(paper)
    if row.get("pdf_url") or not (row.get("metadata") or {}).get("presentation_asset_urls"):
        return row
    # Old catalogues sometimes saved only the slides. Revisit the selected
    # official event, which may list a separate paper PDF after the slides.
    url = clean(row.get("url"))
    parsed = urlparse(url)
    if parsed.hostname != "icml.cc" or not re.fullmatch(rf"/virtual/{row.get('year')}/(?:poster|paper|oral|spotlight)/[0-9]+/?", parsed.path):
        return row
    try:
        r = response(url, timeout=20)
    except (requests.RequestException, RuntimeError):
        return row
    if urlparse(r.url).hostname == parsed.hostname and _url_key(r.url) == _url_key(url):
        pdf = _detail_pdf(BeautifulSoup(r.text, "html.parser"), r.url)
        if pdf:
            return {**row, "pdf_url": pdf}
    return row


def _detail(row):
    r=response(row["url"],timeout=30); s=BeautifulSoup(r.text,"html.parser"); text=s.get_text("\n",strip=True)
    meta=s.find("meta",attrs={"name":"citation_abstract"})
    row["abstract"]=clean(meta.get("content")) if meta else _marker(
        text,
        "Abstract",
        ["Lay Summary", "Video", "Poster", "Chat", "BibTeX"],
    )
    row["authors"]=metadata_authors(s)
    row.update(clean_paper_links(row))
    row["pdf_url"] = (_detail_pdf(s, r.url) or _paper_pdf(row.get("pdf_url"))
                      or _paper_pdf((row.get("metadata") or {}).get("official_paper_url")))
    if not abstract_is_real(row.get("abstract")): official_pdf_abstract(row,source="official_icml_pdf")
    row.setdefault("metadata",{})["detail_receipt"]=receipt(r)

def fetch_metadata(spec):
    year=int(spec["years"][0]); list_url=f"https://icml.cc/virtual/{year}/papers.html"; r=catalog_response(list_url,label="ICML",year=year,timeout=90,not_found_is_authoritative=True)
    poster_events,events_by_url,events_by_title,presentations,presentation_sources,events_receipt=_official_events(year,list_url)
    s=BeautifulSoup(r.text,"html.parser"); rows=[]; seen=set(); discovered=set(); matched_event_ids=set(); duplicate_aliases=[]
    paper_path=re.compile(rf"/virtual/{year}/(?:poster|oral|paper|spotlight)/[^/]+",re.I)
    for a in s.find_all("a",href=True):
        href=str(a.get("href") or ""); title=clean(a.get_text(" ",strip=True)); url=urljoin(list_url,href)
        if not paper_path.fullmatch(_url_key(url)) or url in discovered: continue
        if not title:raise IncompleteCatalogError(f"ICML {year} official paper entry has an empty title: {url}")
        discovered.add(url)
        event=events_by_url.get(_url_key(url))
        if event is None:
            candidates=events_by_title.get(_title_key(title)) or []
            event=candidates[0] if len(candidates)==1 else None
        if event is None:
            raise IncompleteCatalogError(f"ICML {year} virtual paper has no unique official event record: {title}")
        event_id=str(event.get("id"))
        if event_id in matched_event_ids:
            duplicate_aliases.append({"title":title,"url":url,"event_id":event_id})
            continue
        matched_event_ids.add(event_id); source_url=clean(event.get("sourceurl")); track=_track_from_source(source_url) or ("Conference" if year==2021 else "")
        paper_url=clean(event.get("paper_url") or event.get("paperurl")); paper_pdf_url=clean(event.get("paper_pdf_url") or event.get("paperpdfurl"))
        openreview_match=re.search(r"openreview\.net/(?:forum|pdf)\?id=([A-Za-z0-9_-]+)",f"{paper_url} {paper_pdf_url}",re.I)
        event_authors=event.get("authors") if isinstance(event.get("authors"),list) else []
        authors=[clean(item.get("fullname") if isinstance(item,dict) else item) for item in event_authors]
        row={"title":title,"abstract":clean(event.get("abstract")),"authors":[name for name in authors if name],"published":"","year":year,"url":url,"pdf_url":paper_pdf_url,"venue":"ICML","categories":[clean(event.get("topic"))] if clean(event.get("topic")) else [],"identifiers":{"openreview_id":openreview_match.group(1) if openreview_match else ""},"metadata":{"official_index":list_url,"icml_event_id":event_id,"icml_source_url":source_url,"official_paper_url":paper_url,"official_paper_pdf_url":paper_pdf_url,"decision":clean(event.get("decision")),"related_event_ids":event.get("related_events_ids") or []}}
        if not set_track(row,track,source="icml_official_event_sourceurl"):
            raise IncompleteCatalogError(f"ICML {year} event has an unknown official source track: {source_url}")
        set_presentation_type(row,presentations.get(event_id),source=presentation_sources.get(event_id))
        seen.add(url); rows.append(row)
    if len(matched_event_ids)!=len(poster_events):
        missing=[clean(item.get("name")) for item in poster_events if str(item.get("id")) not in matched_event_ids]
        raise IncompleteCatalogError(
            f"ICML {year} official poster-base catalog does not match the virtual index: "
            f"events={len(poster_events)}, matched={len(matched_event_ids)}, examples={missing[:5]}"
        )
    checkpointed_details(spec,rows,adapter="icml_official_virtual",enrich=_detail,workers=worker_count(spec,16))
    rows = [clean_paper_links(row) for row in rows]
    result,details=finish(spec,rows,adapter="icml_official_virtual",requests=[receipt(r),events_receipt],proof="official_icml_virtual_index_and_event_catalog_exhausted_and_all_details_enriched",discovered_count=len(rows))
    if duplicate_aliases:
        details["official_duplicate_virtual_aliases"]=duplicate_aliases
        details["official_index_candidate_count"]=len(discovered)
    return result,details

def pdf_candidates(paper:dict[str,Any]):
    paper = clean_paper_links(paper)
    rows=explicit_pdf(paper,"icml_official_pdf",SOURCE)
    metadata = paper.get("metadata") or {}
    locations = [paper.get("url"), paper.get("pdf_url"), metadata.get("official_paper_url"),
                 metadata.get("official_paper_pdf_url"), metadata.get("pdf_url"), metadata.get("url")]
    for volume, pid in dict.fromkeys(match.groups() for url in locations if (match := _pmlr_record(url))):
        rows.extend([{"url":f"https://proceedings.mlr.press/{volume}/{pid}/{pid}.pdf","kind":"icml_pmlr_pdf","official_source":SOURCE},{"url":f"https://raw.githubusercontent.com/mlresearch/{volume}/main/assets/{pid}/{pid}.pdf","kind":"icml_pmlr_raw_pdf","official_source":SOURCE}])
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=16,pdf_workers=4,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=validate_fulltext_identity,fulltext_resolver=resolve_paper,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,
    official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    owner_hosts=("proceedings.mlr.press","pmlr.press","icml.cc"),venue_tokens=("icml",),
)
