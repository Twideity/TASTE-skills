"""Public API-v2 submission snapshots, independent of accepted proceedings."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import re
import unicodedata
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .base import Channel, FullTextCachePolicy, FullTextPolicy, MetadataPolicy
from .runtime import IncompleteCatalogError, abstract_is_real, assert_required_metadata, clean
from ..http import bounded_request_policy, create_openreview_client, redact_message
from ..storage import METADATA_CACHE_ROOT, now_iso, read_json, stable_hash, utc_run_id, write_json

ID = "openreview_submissions"
SCHEMA = 1
REQUIRED = ("title", "year", "url", "identifiers.openreview_id", "metadata.submission_status")
STATUS_FIELDS = {
    "submission_venue_id": "under_review",
    "withdrawn_venue_id": "withdrawn",
    "desk_rejected_venue_id": "desk_rejected",
    "rejected_venue_id": "rejected",
}


def scope(spec: dict[str, Any]) -> dict[str, Any]:
    venue = clean(spec.get("venue_id"))
    years = spec.get("years") or []
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", venue):
        raise ValueError("openreview_submissions requires an exact OpenReview venue ID")
    if len(years) != 1 or str(years[0]) not in venue.split("/") or not re.fullmatch(r"20\d{2}", str(years[0])):
        raise ValueError("openreview_submissions requires one year matching the venue ID")
    if spec.get("complete_catalog") is not True:
        raise ValueError("openreview_submissions requires complete_catalog=true")
    forbidden = ("limit", "max_results", "sample_limit", "query", "queries", "categories", "tracks", "statuses", "invitation", "start_date", "end_date")
    if any(key in spec for key in forbidden) or spec.get("latest_usable_year") is True:
        raise ValueError("Submission acquisition must include every public status, without filters or year fallback")
    return {"venue_id": venue, "years": [int(years[0])], "complete_catalog": True}


def _value(content, key):
    value = content.get(key)
    if isinstance(value, dict):
        readers = value.get("readers")
        if readers is not None and "everyone" not in readers:
            return None
        return value.get("value")
    return value


def _venue_settings(venue, content):
    invitation = clean(_value(content, "submission_id"))
    if not invitation:
        name = clean(_value(content, "submission_name"))
        invitation = f"{venue}/-/{name}" if name else ""
    if not invitation.startswith(venue + "/-/"):
        raise IncompleteCatalogError("Official group did not declare a matching Submission invitation")
    statuses = {venue: "accepted"}
    statuses.update({clean(_value(content, key)): label for key, label in STATUS_FIELDS.items() if _value(content, key)})
    return invitation, statuses


def _public_submission(locator, client, groups):
    """Look up one current public API-v2 forum and its venue's decision invitation."""
    identifier = locator
    if "://" in locator:
        url = urlsplit(locator)
        ids = parse_qs(url.query).get("id", [])
        if url.scheme != "https" or url.netloc != "openreview.net" or url.path not in {"/forum", "/pdf"} or len(ids) != 1:
            raise ValueError("Expected an official OpenReview forum or PDF URL with one note ID")
        identifier = ids[0]
    elif locator.startswith(("openreview_submission:", "openreview_id:")):
        identifier = locator.split(":", 1)[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ValueError("Expected a case-sensitive OpenReview note ID")

    with bounded_request_policy(max_attempts=1, max_wait_seconds=30, wall_timeout_seconds=90):
        notes = client.get_notes(id=identifier, details="directReplies")
        if len(notes) != 1 or notes[0].id != identifier or "everyone" not in (notes[0].readers or []):
            raise ValueError("Exact public API-v2 note was not returned")
        note = notes[0]
        if note.forum != identifier or note.replyto or not note.domain:
            raise ValueError("Expected a submission forum, not a reply or review")
        if note.domain not in groups:
            groups[note.domain] = client.get_group(note.domain)
        group = groups[note.domain]
    settings = group.content or {}
    invitation, statuses = _venue_settings(note.domain, settings)
    if group.id != note.domain or invitation not in (note.invitations or []):
        raise ValueError("Note was not submitted through the venue's submission invitation")

    # Only the decision invitation for this specific submission can supply a decision.
    submission_name = _value(settings, "submission_name") or invitation.rsplit("/", 1)[-1]
    paper_group = f"{group.id}/{submission_name}{note.number}"
    decision_name = _value(settings, "decision_name")
    decision_invitation = f"{paper_group}/-/{decision_name}" if decision_name else None
    decision_field = _value(settings, "decision_field_name") or "decision"
    forum_url = f"https://openreview.net/forum?id={identifier}"
    decisions = []
    for reply in note.details["directReplies"]:
        if (reply.get("forum") != identifier or reply.get("replyto") != identifier
                or "everyone" not in (reply.get("readers") or [])
                or not decision_invitation or decision_invitation not in (reply.get("invitations") or [])):
            continue
        decision = _value(reply.get("content") or {}, decision_field)
        if decision:
            decisions.append({"decision": decision, "signatures": reply.get("signatures", []),
                              "url": f"{forum_url}&noteId={reply['id']}"})

    content = note.content or {}
    venueid = _value(content, "venueid")
    dates = {key: datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()
             for key, value in (("note_created_at", note.cdate), ("note_first_public_at", note.odate),
                                ("venue_marked_accepted_at", note.pdate), ("note_modified_at", note.mdate))
             if value is not None}
    return {"status": "ok", "checked_at": now_iso(), "openreview_id": identifier, "url": forum_url,
            "title": _value(content, "title"), "authors": _value(content, "authors") or [],
            "venue_group": group.id, "submission_venueid": venueid, "submission_status": statuses.get(venueid, "unknown"),
            "decision_invitation": decision_invitation, "public_decisions": decisions,
            "dates": dates, "pdf_revision": _value(content, "pdf")}


def submissions(locators):
    with bounded_request_policy(max_attempts=1, max_wait_seconds=30, wall_timeout_seconds=60):
        client = create_openreview_client()
    groups, items = {}, []
    for locator in locators:
        try:
            item = _public_submission(locator, client, groups)
        except Exception as exc:
            item = {"status": "unavailable", "message": redact_message(exc)[:300]}
        items.append({"requested": locator, **item})
    checked = sum(item["status"] == "ok" for item in items)
    return {"status": "ok" if checked == len(items) else "partial" if checked else "unavailable", "items": items}


def _cache_dir(spec):
    return METADATA_CACHE_ROOT / ID / stable_hash(scope(spec))


def metadata_cache_path(spec) -> Path:
    # Each refreshed snapshot keeps its own path, so historical runs remain
    # bound to their original receipt rather than a later overwritten catalog.
    files = sorted(_cache_dir(spec).glob("*.json"))
    return files[-1] if files else _cache_dir(spec) / "missing.json"


def _record(note, selected, statuses, snapshot):
    from ..metadata import normalize

    if "everyone" not in (note.readers or []):
        return None
    identifier = clean(note.id)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise IncompleteCatalogError("Invalid submission note ID")
    content = note.content or {}
    venueid = clean(_value(content, "venueid"))
    venue = selected["venue_id"]
    if venueid and venueid != venue and not venueid.startswith(venue + "/"):
        raise IncompleteCatalogError("Submission belongs to a different venue")
    authors = _value(content, "authors")
    authors = [clean(name) for name in authors if clean(name)] if isinstance(authors, list) else []
    pdf = clean(_value(content, "pdf"))
    return normalize({
        "channel": ID, "venue": venue, "year": selected["years"][0],
        "title": clean(_value(content, "title")), "abstract": clean(_value(content, "abstract")),
        "authors": authors, "published": "",  # A submission is not a publication date.
        "url": f"https://openreview.net/forum?id={identifier}",
        "pdf_url": f"https://openreview.net/pdf?id={identifier}" if pdf else "",
        "identifiers": {"openreview_id": identifier},
        "metadata": {
            "openreview_venue_id": venue, "submission_number": note.number,
            "submission_venueid": venueid, "submission_status": statuses.get(venueid, "unknown"),
            "publication_stage": "submission", "public_note": True,
            "author_visibility": "public" if authors else "anonymous_or_not_public",
            "has_usable_abstract": abstract_is_real(_value(content, "abstract")),
            "primary_area": _value(content, "primary_area"), "keywords": _value(content, "keywords"),
            "pdf_revision": pdf, "snapshot_as_of": snapshot,
            "openreview_cdate": note.cdate, "openreview_mdate": note.mdate,
        },
    }, ID)


def validate_cache(payload, spec):
    if not isinstance(payload, dict):
        return False, {"reason": "invalid_payload"}
    rows = payload.get("papers")
    receipt = payload.get("receipt") or {}
    selected = scope(spec)
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("identifiers"), dict) for row in rows):
        return False, {"reason": "missing_papers"}
    ids = [(row.get("identifiers") or {}).get("openreview_id") for row in rows]
    valid = (
        payload.get("schema_version") == SCHEMA and payload.get("source") == selected
        and receipt.get("status") == "complete" and receipt.get("coverage_scope") == "snapshot"
        and receipt.get("exhaustion_proof") == "submission_cursor_exhausted_and_counts_reconciled"
        and receipt.get("terminal_empty_page") is True
        and bool(receipt.get("snapshot_as_of")) and receipt.get("snapshot_as_of") == payload.get("fetched_at")
        and receipt.get("initial_api_count") == receipt.get("final_api_count") == receipt.get("visible_note_count")
        and receipt.get("public_count") == len(rows) == len(set(ids))
        and len(rows) + int(receipt.get("nonpublic_notes_excluded", -1)) == receipt.get("visible_note_count")
        and all(row.get("channel") == ID and row.get("year") == selected["years"][0]
                and (row.get("metadata") or {}).get("public_note") is True
                and row["metadata"].get("openreview_venue_id") == selected["venue_id"]
                and row["metadata"].get("snapshot_as_of") == receipt.get("snapshot_as_of") for row in rows)
    )
    if valid and rows:
        try:
            assert_required_metadata(ID, rows, REQUIRED)
        except (ValueError, RuntimeError):
            valid = False
    return bool(valid), {"scope": selected, "public_count": len(rows), "valid": bool(valid)}


def select_for_reading(run_dir: Path, ids=None, *, all_submissions=False):
    """Explicit acquisition selection; it is not a scientific relevance score."""
    from ..pipeline import _require_plan_unchanged, _require_stage_allowed
    from ..storage import require_run, run_lock, update_run

    directory = require_run(run_dir)
    with run_lock(directory, "shortlist"):
        plan = _require_stage_allowed(directory, "shortlist")
        _require_plan_unchanged(directory, plan)
        if plan["workflow"]["stop_after"] == "recommendation":
            raise ValueError("Recommendation runs require metadata scoring and the normal shortlist command")
        metadata = read_json(directory / "metadata.json", {})
        rows = metadata.get("papers") or []
        if metadata.get("status") != "complete" or not rows or any(row.get("channel") != ID for row in rows):
            raise ValueError("select-submissions requires complete, submission-only metadata")
        requested = list(ids or [])
        if bool(requested) == bool(all_submissions) or len(set(requested)) != len(requested):
            raise ValueError("Select distinct exact note IDs or --all, but not both")
        known = {row["identifiers"]["openreview_id"]: row for row in rows}
        if any(note_id not in known for note_id in requested):
            raise ValueError("Requested note ID is not in this public submission snapshot (IDs are case sensitive)")
        selected = rows if all_submissions else [known[note_id] for note_id in requested]
        payload = {"schema_version": 1, "run_id": directory.name, "target_count": len(selected),
                   "actual_count": len(selected), "shortfall": 0, "papers": selected,
                   "metadata_fingerprint": metadata["metadata_fingerprint"],
                   "selection_method": "explicit_submission_ids" if requested else "all_public_submissions",
                   "generated_at": now_iso()}
        path = write_json(directory / "shortlist.json", payload)
        update_run(directory, stage="shortlist_ready", counts={"shortlist_actual": len(selected)})
        return {"status": "selected", "count": len(selected), "selection_method": payload["selection_method"], "shortlist_path": str(path)}


def fetch_metadata(spec):
    from ..metadata import _cache_fresh

    selected = scope(spec)
    policy = spec.get("_cache_policy", "reuse")
    path = metadata_cache_path(spec)
    payload = read_json(path, {})
    max_age = min(1 / 24, float(spec.get("_metadata_cache_max_age_days", 1 / 24)))
    if policy in {"reuse", "only"} and validate_cache(payload, spec)[0] and (policy == "only" or _cache_fresh(payload, max_age)):
        return payload["papers"], {**payload["receipt"], "cache_status": "hit", "cache_path": str(path)}
    if policy == "only":
        raise FileNotFoundError("No complete public submission snapshot for this exact venue/year")
    with bounded_request_policy(max_attempts=1, max_wait_seconds=30, wall_timeout_seconds=60):
        client = create_openreview_client()
        group = client.get_group(selected["venue_id"])
    content = group.content or {}
    invitation, statuses = _venue_settings(selected["venue_id"], content)
    snapshot = now_iso()
    rows, seen, pages = [], set(), []
    excluded = 0
    after = None
    while True:
        with bounded_request_policy(max_attempts=1, max_wait_seconds=30, wall_timeout_seconds=90):
            if after is None:
                notes, total = client.get_notes(invitation=invitation, sort="id", limit=1000, with_count=True)
            else:
                notes = client.get_notes(invitation=invitation, sort="id", limit=1000, after=after)
        pages.append({"after": after, "count": len(notes), "retrieved_at": now_iso()})
        for note in notes:
            if not note.id or note.id in seen:
                raise IncompleteCatalogError("Submission cursor repeated a note ID")
            seen.add(note.id)
            row = _record(note, selected, statuses, snapshot)
            if row is None:
                excluded += 1
            else:
                rows.append(row)
        if not notes:
            break
        after = notes[-1].id
    with bounded_request_policy(max_attempts=1, max_wait_seconds=30, wall_timeout_seconds=45):
        _, final_total = client.get_notes(invitation=invitation, sort="id", limit=1, with_count=True)
    if total != final_total or len(seen) != total:
        raise IncompleteCatalogError(f"Submission count changed or pagination is incomplete: before={total}, after={final_total}, unique={len(seen)}")
    if rows:
        assert_required_metadata(ID, rows, REQUIRED)
    receipt = {
        "status": "complete", "coverage_scope": "snapshot", "snapshot_as_of": snapshot,
        "completed_at": now_iso(), "invitation": invitation, "exhausted": True,
        "initial_api_count": total, "final_api_count": final_total, "visible_note_count": len(seen),
        "public_count": len(rows), "nonpublic_notes_excluded": excluded, "terminal_empty_page": True,
        "exhaustion_proof": "submission_cursor_exhausted_and_counts_reconciled", "requests": pages,
        "submission_status_counts": dict(Counter(row["metadata"]["submission_status"] for row in rows)),
        "anonymous_author_count": sum(not row["authors"] for row in rows),
        "missing_or_placeholder_abstract_count": sum(not row["metadata"]["has_usable_abstract"] for row in rows),
    }
    payload = {"schema_version": SCHEMA, "channel": ID, "source": selected, "fetched_at": snapshot, "papers": rows, "receipt": receipt}
    if not validate_cache(payload, spec)[0]:
        raise IncompleteCatalogError("Submission snapshot failed its cache contract")
    path = _cache_dir(spec) / f"{utc_run_id()}.json"
    write_json(path, payload)
    return rows, {**receipt, "cache_status": "miss", "cache_path": str(path)}


def cache_identity(paper):
    metadata = paper.get("metadata") or {}
    return {"channel": ID, "openreview_id": (paper.get("identifiers") or {}).get("openreview_id", ""),
            "pdf_revision": metadata.get("pdf_revision", ""),
            "public_metadata": stable_hash({"title": paper.get("title"), "abstract": paper.get("abstract"),
                                             "authors": paper.get("authors"), "venueid": metadata.get("submission_venueid")})}


def authenticated_attachment(paper, client):
    identity = cache_identity(paper)
    metadata = paper.get("metadata") or {}
    if not identity["openreview_id"] or not identity["pdf_revision"]:
        return b"", {"kind": "openreview_authenticated_attachment", "accepted": False, "reason": "submission_has_no_public_pdf"}

    def verify_current():
        note = client.get_note(identity["openreview_id"])
        content = note.content or {}
        if (note.id != identity["openreview_id"] or "everyone" not in (note.readers or [])
                or clean(_value(content, "pdf")) != identity["pdf_revision"]
                or clean(_value(content, "title")) != clean(paper.get("title"))
                or clean(_value(content, "venueid")) != metadata.get("submission_venueid")):
            raise RuntimeError("Submission changed or is no longer public; reacquire its metadata before reading")

    verify_current()
    body = client.get_attachment(id=identity["openreview_id"], field_name="pdf")
    verify_current()
    return body, {"kind": "openreview_authenticated_attachment", **identity,
                  "authenticated": bool(client.token), "attachment_field": "pdf",
                  "revision_verified": True, "revision_checked_at": now_iso(), "content_length": len(body)}


def _title_key(value):
    return "".join(char.casefold() for char in unicodedata.normalize("NFKC", clean(value)) if char.isalnum())


def validate_fulltext_identity(paper, text, attempt, baseline_ok):
    # Review line numbers and line-wrap hyphenation are layout, not identity.
    # This title-only baseline is confined to source/revision-verified public
    # submissions: even a withdrawn note may still have an anonymous PDF.
    header = []
    for line in text.splitlines():
        line = line.strip()
        if not line or re.fullmatch(r"\d{3,4}", line):
            continue
        if _title_key(line) == "abstract":
            break
        header.append(line)
        if len(header) >= 80:
            break
    title = _title_key(paper.get("title"))
    title_match = bool(title and not title.isdecimal() and title in _title_key(" ".join(header)))
    identity = cache_identity(paper)
    evidence = attempt.get("identity_evidence") or {}
    bound = bool(identity["openreview_id"] and identity["pdf_revision"]
                 and attempt.get("kind") == "openreview_authenticated_attachment"
                 and attempt.get("openreview_id") == identity["openreview_id"]
                 and evidence.get("type") == "openreview_id" and evidence.get("openreview_id") == identity["openreview_id"]
                 and attempt.get("pdf_revision") == identity["pdf_revision"]
                 and attempt.get("attachment_field") == "pdf" and attempt.get("revision_verified") is True)
    variant={}
    if bound and not title_match:
        # A public note can retain its old title while its exact PDF revision has
        # a small title edit. Corroborate with the front-matter abstract, never
        # with references or arbitrary body text, and retain the discrepancy.
        from ..fulltext import _best_full_text_title, _front_abstract_agreement
        observed_title,similarity,_=_best_full_text_title(paper,text)
        abstract_words,coverage,agreement=_front_abstract_agreement(paper,text)
        verified=bool(similarity>=0.82 and abstract_words>=40 and coverage>=0.9 and agreement>=0.85)
        variant={"verified":verified,"pdf_title":observed_title,"title_similarity":similarity,
                 "abstract_token_coverage":coverage,"abstract_token_agreement":agreement}
    accepted = bound and (title_match or variant.get("verified") is True)
    return accepted, {"channel": ID, "front_matter_title_match": title_match, "exact_note_and_pdf_revision": bound,
                      "title_variant":variant,"anonymous_pdf_allowed": True, "accepted": accepted}


CHANNEL = Channel(
    id=ID, kind="submissions", official_source="OpenReview public API-v2 submissions",
    paper_matcher=lambda paper: paper.get("channel") == ID,
    metadata=MetadataPolicy(fetcher=fetch_metadata, schema=SCHEMA, workers=1, cache_validator=validate_cache,
                            cache_path=metadata_cache_path, required_fields=REQUIRED),
    fulltext=FullTextPolicy(workers=1, candidates=lambda paper: [], identity_validator=validate_fulltext_identity,
                           html_policy=lambda paper, url: (False, "Use the revision-checked public submission attachment"),
                           official_candidate_kinds=(), fallback_routes=("openreview_authenticated",), allow_pmc_xml=False,
                           authenticated_attachment=authenticated_attachment),
    fulltext_cache=FullTextCachePolicy(schema=1, identity_builder=cache_identity,
                                      alias_builder=lambda paper: [f"channel:{ID}|{stable_hash(cache_identity(paper))}"],
                                      matcher=lambda paper, cached: cache_identity(paper) == cache_identity(cached)),
)
