from __future__ import annotations
import re
import time
from typing import Any
from .base import PRESENTATION_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean, finish, required_metadata_audit, set_presentation_type, set_track
from .shared import explicit_pdf
from ..credentials import openreview_settings
from ..http import service_call
from ..storage import DATA_ROOT, read_json, write_json
ID="iclr"; SOURCE="OpenReview / ICLR Proceedings"
FULLTEXT_IDENTIFIERS=("openreview_id","doi"); FULLTEXT_HOSTS=("openreview.net",)
FULLTEXT_OFFICIAL_KINDS=("iclr_official_pdf","iclr_openreview_pdf")
REQUIRED_METADATA_FIELDS=(*PRESENTATION_METADATA_FIELDS,)
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title","chatpaper_openreview","openreview_authenticated")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("openreview_id",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def _value(v):return v.get("value") if isinstance(v,dict) and "value" in v else v
def _values(*items):
    rows=[]
    for item in items:
        value=_value(item)
        values=value if isinstance(value,list) else [value]
        rows.extend(clean(entry) for entry in values if clean(entry))
    return list(dict.fromkeys(rows))
def _presentation_type(value):
    label=clean(value).lower()
    if re.search(r"\boral\b",label):return "oral"
    if re.search(r"\b(?:spotlight|highlight)\b",label):return "spotlight"
    if re.search(r"\bposter\b",label):return "poster"
    return ""
def _staged_page_ok(payload,venue_id,offset):
    try:
        papers=payload.get("papers")
        return isinstance(payload,dict) and payload.get("schema_version") in {2,3} and payload.get("venue_id")==venue_id and payload.get("offset")==offset and isinstance(papers,list) and int(payload.get("source_count") or 0)==len(papers) and required_metadata_audit(papers,PRESENTATION_METADATA_FIELDS)["required_metadata_complete"]
    except (AttributeError,TypeError,ValueError):
        return False
def fetch_metadata(spec):
    import openreview
    year=int(spec["years"][0]); settings=openreview_settings()
    try:
        client_factory=(
            (lambda:openreview.api.OpenReviewClient(baseurl="https://api2.openreview.net",username=settings["username"] or None,password=settings["password"] or None))
            if year>=2024 else
            (lambda:openreview.Client(baseurl="https://api.openreview.net",username=settings["username"] or None,password=settings["password"] or None))
        )
        client,login_errors=service_call("openreview",client_factory,max_attempts=5)
    except Exception as exc:raise RuntimeError(f"ICLR OpenReview client initialization failed: {type(exc).__name__}: {str(exc)[:300]}") from exc
    venue_id=f"ICLR.cc/{year}/Conference"; rows=[]; offset=0; requests=[]
    stage_dir=DATA_ROOT/"state"/"venue-staging"/ID/str(year)/"openreview"/"pages"
    while True:
        page_limit=1000
        stage_path=stage_dir/f"{offset:06d}.json"; staged=read_json(stage_path,{})
        if _staged_page_ok(staged,venue_id,offset):
            page_rows=staged["papers"]; source_count=int(staged.get("source_count") or len(page_rows)); raw_source_count=int(staged.get("raw_source_count") or source_count); errors=[]; cache_status="staging_cache_hit"
        else:
            notes,errors=service_call("openreview",lambda:client.get_notes(content={"venueid":venue_id},limit=page_limit,offset=offset),max_attempts=5)
            raw_source_count=len(notes)
            page_rows=[]
            for note in notes:
                content=getattr(note,"content",{}) or {}; title=clean(_value(content.get("title"))); abstract=clean(_value(content.get("abstract")))
                if not title:continue
                authors=_value(content.get("authors")) or []; authors=authors if isinstance(authors,list) else [clean(authors)]
                note_id=clean(getattr(note,"id","")); doi=clean(_value(content.get("doi")))
                categories=_values(content.get("primary_area"),content.get("subject_areas"),content.get("keywords"))
                official_venue=clean(_value(content.get("venue")) or _value(content.get("Venue")) or _value(content.get("track")) or _value(content.get("Track")))
                presentation_type=_presentation_type(official_venue)
                if not presentation_type:continue
                row={"title":title,"abstract":abstract,"authors":[clean(x) for x in authors if clean(x)],"published":"","year":year,"url":f"https://openreview.net/forum?id={note_id}","pdf_url":f"https://openreview.net/pdf?id={note_id}","venue":"ICLR","categories":categories,"identifiers":{"openreview_id":note_id,"doi":doi},"metadata":{"openreview_venue_id":venue_id,"openreview_venue":official_venue}}
                set_track(row,clean(venue_id.rsplit("/",1)[-1]).replace("_"," "),source="openreview_venueid")
                set_presentation_type(row,presentation_type,source="openreview_venue")
                page_rows.append(row)
            source_count=len(page_rows)
            if page_rows and required_metadata_audit(page_rows,PRESENTATION_METADATA_FIELDS)["required_metadata_complete"]:
                write_json(stage_path,{"schema_version":3,"venue_id":venue_id,"offset":offset,"raw_source_count":raw_source_count,"source_count":source_count,"papers":page_rows})
            cache_status="fetched"
        requests.append({"route":"content.venueid","venue_id":venue_id,"openreview_api":"v2" if year>=2024 else "v1","offset":offset,"raw_source_count":raw_source_count,"source_count":source_count,"excluded_nonaccepted_count":raw_source_count-source_count,"count":len(page_rows),"retry_errors":errors,"cache_status":cache_status})
        rows.extend(page_rows); offset+=raw_source_count
        if raw_source_count<page_limit:break
        time.sleep(2.1)
    result,receipt=finish(spec,rows,adapter="openreview",requests=requests,proof="openreview_venueid_pagination_exhausted",discovered_count=sum(int(item.get("source_count") or 0) for item in requests),authoritative_empty=True)
    receipt["login_retry_errors"]=login_errors
    return result,receipt
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"iclr_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; note=clean(ids.get("openreview_id"))
    if note:rows.insert(0,{"url":f"https://openreview.net/pdf?id={note}","kind":"iclr_openreview_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=4,metadata_workers=1,pdf_workers=1,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    venue_tokens=("iclr",),
)
