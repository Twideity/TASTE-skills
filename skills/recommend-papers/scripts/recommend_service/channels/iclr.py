from __future__ import annotations
import re
from datetime import datetime, timezone
from typing import Any
from .base import CONFERENCE_METADATA_FIELDS
from .fulltext_common import identity_validator
from .registration import conference_channel
from .runtime import clean, finish, required_metadata_audit, set_presentation_type, set_track, IncompleteCatalogError
from .shared import explicit_pdf
from ..credentials import openreview_settings
from ..http import create_openreview_client, openreview_retry_history
from ..storage import DATA_ROOT, read_json, write_json, now_iso
ID="iclr"; SOURCE="OpenReview / ICLR Proceedings"
FULLTEXT_IDENTIFIERS=("openreview_id","doi"); FULLTEXT_HOSTS=("openreview.net",)
FULLTEXT_OFFICIAL_KINDS=("iclr_official_pdf","iclr_openreview_pdf")
REQUIRED_METADATA_FIELDS=(*CONFERENCE_METADATA_FIELDS,"metadata.public_note")
FULLTEXT_FALLBACK_ROUTES=("metadata_pdf","openalex_doi","unpaywall_doi","semantic_scholar_title","hal_title","arxiv_title","chatpaper_openreview","openreview_authenticated")
FULLTEXT_IDENTITY_VALIDATOR=identity_validator(ID,identifiers=FULLTEXT_IDENTIFIERS,official_hosts=FULLTEXT_HOSTS,official_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,required_official_identifiers=("openreview_id",),fallback_routes=FULLTEXT_FALLBACK_ROUTES)
def _value(v):
    if isinstance(v,dict) and v.get("readers") is not None and "everyone" not in v["readers"]:return None
    return v.get("value") if isinstance(v,dict) and "value" in v else v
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
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(payload["fetched_at"].replace("Z","+00:00"))).total_seconds()
        return isinstance(payload,dict) and payload.get("schema_version")==5 and 0<=age<=3600 and payload.get("venue_id")==venue_id and payload.get("offset")==offset and isinstance(papers,list) and int(payload.get("source_count") or 0)==len(papers) and required_metadata_audit(papers,REQUIRED_METADATA_FIELDS)["required_metadata_complete"]
    except (AttributeError,KeyError,TypeError,ValueError):
        return False

def _staged_snapshot(stage_dir,venue_id):
    """Reuse a complete recent traversal, never a cached prefix plus live pages."""
    pages={};offset=0;snapshot_id=None
    while True:
        page=read_json(stage_dir/f"{offset:06d}.json",{})
        if not _staged_page_ok(page,venue_id,offset) or not page.get("snapshot_id"):return {}
        if snapshot_id is not None and page["snapshot_id"]!=snapshot_id:return {}
        snapshot_id=page["snapshot_id"];pages[offset]=page
        raw_count=int(page.get("raw_source_count") or 0)
        if raw_count<1000:return pages
        if raw_count!=1000:return {}
        offset+=raw_count

def fetch_metadata(spec):
    year=int(spec["years"][0]); settings=openreview_settings()
    try:
        client=create_openreview_client(api_version=2 if year>=2024 else 1); login_errors=openreview_retry_history(client)
    except Exception as exc:raise RuntimeError(f"ICLR OpenReview client initialization failed: {type(exc).__name__}: {str(exc)[:300]}") from exc
    venue_id=f"ICLR.cc/{year}/Conference"; rows=[]; offset=0; requests=[];seen_ids=set()
    stage_dir=DATA_ROOT/"state"/"venue-staging"/ID/str(year)/"openreview"/"pages"
    staged_pages=_staged_snapshot(stage_dir,venue_id) if spec.get("_cache_policy")!="refresh" else {}
    snapshot_id=now_iso()
    while True:
        page_limit=1000
        stage_path=stage_dir/f"{offset:06d}.json"; staged=staged_pages.get(offset,{})
        if staged:
            page_rows=staged["papers"]; source_count=int(staged.get("source_count") or len(page_rows)); raw_source_count=int(staged.get("raw_source_count") or source_count); excluded_nonpublic=int(staged.get("excluded_nonpublic_count") or 0); errors=[]; cache_status="staging_cache_hit"; fetched_at=staged["fetched_at"]
        else:
            notes=client.get_notes(content={"venueid":venue_id},limit=page_limit,offset=offset); errors=openreview_retry_history(client)
            raw_source_count=len(notes)
            page_rows=[];excluded_nonpublic=0;fetched_at=now_iso()
            for note in notes:
                if "everyone" not in (getattr(note,"readers",None) or []):
                    excluded_nonpublic+=1;continue
                content=getattr(note,"content",{}) or {}; title=clean(_value(content.get("title"))); abstract=clean(_value(content.get("abstract")))
                if not title:raise IncompleteCatalogError("ICLR public accepted record has no title")
                authors=_value(content.get("authors")) or []; authors=authors if isinstance(authors,list) else [clean(authors)]
                note_id=clean(getattr(note,"id","")); doi=clean(_value(content.get("doi")))
                categories=_values(content.get("primary_area"),content.get("subject_areas"),content.get("keywords"))
                official_venue=clean(_value(content.get("venue")) or _value(content.get("Venue")) or _value(content.get("track")) or _value(content.get("Track")))
                if re.search(r"\b(?:rejected|withdrawn|desk reject)\b",official_venue,re.I):continue
                presentation_type=_presentation_type(official_venue)
                if not note_id:raise IncompleteCatalogError("ICLR public accepted record has no note ID")
                row={"title":title,"abstract":abstract,"authors":[clean(x) for x in authors if clean(x)],"published":"","year":year,"url":f"https://openreview.net/forum?id={note_id}","pdf_url":f"https://openreview.net/pdf?id={note_id}","venue":"ICLR","categories":categories,"identifiers":{"openreview_id":note_id,"doi":doi},"metadata":{"openreview_venue_id":venue_id,"openreview_venue":official_venue,"public_note":True,"publication_status":"accepted","publication_status_source":"openreview_accepted_venueid","presentation_status":"known" if presentation_type else "not_reported"}}
                set_track(row,clean(venue_id.rsplit("/",1)[-1]).replace("_"," "),source="openreview_venueid")
                set_presentation_type(row,presentation_type,source="openreview_venue")
                page_rows.append(row)
            source_count=len(page_rows)
            if page_rows and required_metadata_audit(page_rows,REQUIRED_METADATA_FIELDS)["required_metadata_complete"]:
                write_json(stage_path,{"schema_version":5,"snapshot_id":snapshot_id,"fetched_at":fetched_at,"excluded_nonpublic_count":excluded_nonpublic,"venue_id":venue_id,"offset":offset,"raw_source_count":raw_source_count,"source_count":source_count,"papers":page_rows})
            cache_status="fetched"
        for row in page_rows:
            note_id=row["identifiers"]["openreview_id"]
            if note_id in seen_ids:raise IncompleteCatalogError("ICLR pagination repeated a public note ID")
            seen_ids.add(note_id)
        requests.append({"route":"content.venueid","venue_id":venue_id,"openreview_api":"v2" if year>=2024 else "v1","offset":offset,"fetched_at":fetched_at,"raw_source_count":raw_source_count,"source_count":source_count,"excluded_nonpublic_count":excluded_nonpublic,"excluded_nonaccepted_count":raw_source_count-source_count-excluded_nonpublic,"count":len(page_rows),"retry_errors":errors,"cache_status":cache_status})
        rows.extend(page_rows); offset+=raw_source_count
        if raw_source_count<page_limit:break
    result,receipt=finish(spec,rows,adapter="openreview",requests=requests,proof="openreview_venueid_pagination_exhausted",discovered_count=sum(int(item.get("source_count") or 0) for item in requests),authoritative_empty=True)
    receipt["login_retry_errors"]=login_errors
    receipt["coverage_scope"]="public accepted OpenReview venue snapshot"
    receipt["excluded_nonpublic_count"]=sum(item["excluded_nonpublic_count"] for item in requests)
    receipt["presentation_not_reported_count"]=sum(not row.get("presentation_type") for row in result)
    receipt["snapshot_as_of"]=min(item["fetched_at"] for item in requests)
    return result,receipt
def pdf_candidates(paper:dict[str,Any]):
    rows=explicit_pdf(paper,"iclr_official_pdf",SOURCE); ids=paper.get("identifiers") if isinstance(paper.get("identifiers"),dict) else {}; note=clean(ids.get("openreview_id"))
    if note:rows.insert(0,{"url":f"https://openreview.net/pdf?id={note}","kind":"iclr_openreview_pdf","official_source":SOURCE})
    return list({r["url"]:r for r in rows}.values())
CHANNEL=conference_channel(
    channel_id=ID,official_source=SOURCE,metadata_fetcher=fetch_metadata,
    metadata_schema=6,metadata_workers=1,pdf_workers=1,
    required_metadata_fields=REQUIRED_METADATA_FIELDS,pdf_builder=pdf_candidates,
    fulltext_identity_validator=FULLTEXT_IDENTITY_VALIDATOR,
    official_fulltext_candidate_kinds=FULLTEXT_OFFICIAL_KINDS,
    fulltext_fallback_routes=FULLTEXT_FALLBACK_ROUTES,
    primary_identifiers=FULLTEXT_IDENTIFIERS,official_fulltext_hosts=FULLTEXT_HOSTS,
    fulltext_schema=4,
    venue_tokens=("iclr",),
)
