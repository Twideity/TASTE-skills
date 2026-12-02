from __future__ import annotations

import html
import json
import shutil
import re
import xml.etree.ElementTree as ET
import copy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .defaults import (
    DEFAULT_ARXIV_CATEGORIES,
    DEFAULT_READING_PREFERENCE,
    COMPREHENSIVE_PROFILE,
    METADATA_ONLY_PROFILE,
)
from .http import get, receipt
from .storage import (
    METADATA_CACHE_ROOT,
    now_iso,
    read_json,
    stable_hash,
    write_json,
)
from .channels import channel_for_spec
from .channels.identifiers import ALL_IDS, canonical
from .channels.registry import catalog_entries
from .channels.runtime import (
    abstract_is_available_or_verified,
    assert_required_metadata,
    clean_abstract,
)


OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
DEFAULT_ARXIV_AI_CATEGORIES = DEFAULT_ARXIV_CATEGORIES
BIORXIV_RECHECK_DAYS = 3
BIORXIV_RECHECK_MAX_AGE_DAYS = 1.0


def clean(value: Any) -> str:
    return " ".join(html.unescape(str(value or "")).split())


def date_text(value: Any) -> str:
    text = clean(value)[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _biorxiv_authors(value: Any) -> list[str]:
    if isinstance(value, list):
        return [clean(item) for item in value if clean(item)]
    return [clean(item) for item in re.split(r"\s*;\s*", clean(value)) if clean(item)]


def _preprint_record(paper):
    ids = paper.get("identifiers") or {}
    source = clean(paper.get("channel") or paper.get("source_type")).lower()
    return (source in {"arxiv", "biorxiv"} or clean(ids.get("europepmc_id")).upper().startswith("PPR/")
            or (paper.get("metadata") or {}).get("is_preprint") is True)


def _publication_locator(paper):
    ids = paper.get("identifiers") or {}
    if ids.get("europepmc_id"):
        return "publication:europepmc:" + clean(ids["europepmc_id"]).lower()
    if paper.get("source_type") == "venue" and clean(paper.get("url")):
        return "url:" + clean(paper["url"])
    return ""


def paper_identity(paper: dict[str, Any]) -> str:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    # A pooled publication with an identifier shared by its preprint can be
    # selected by its own source locator. Existing frozen keys still resolve.
    if paper.get("identity") and paper["identity"] == _publication_locator(paper):
        return paper["identity"]
    if paper.get("channel") == "openreview_submissions" and identifiers.get("openreview_id"):
        # Keep submission snapshots separate from publication records, and
        # preserve OpenReview's case-sensitive IDs.
        return f"openreview_submission:{identifiers['openreview_id']}"
    if clean(paper.get("channel") or paper.get("source_type") or paper.get("venue")).lower() == "arxiv" and clean(identifiers.get("arxiv_id")):
        # arXiv's DOI can name a later journal article; keep its preprint record
        # distinct so different versions' evidence is never silently merged.
        return f"arxiv_id:{clean(identifiers['arxiv_id']).lower()}"
    for key in ("doi", "arxiv_id", "openreview_id", "pmcid", "pmid", "europepmc_id"):
        value = clean(identifiers.get(key) or paper.get(key))
        if key != "openreview_id":
            value = value.lower()
        if value:
            return f"{key}:{value}"
    title = re.sub(r"[^a-z0-9]+", "", clean(paper.get("title")).lower())
    authors = paper.get("authors") if isinstance(paper.get("authors"), list) else []
    first_author = re.sub(r"[^a-z0-9]+", "", clean(authors[0] if authors else "").lower())
    year = clean(paper.get("year") or date_text(paper.get("published"))[:4])
    return f"title:{title}|author:{first_author}|year:{year}"


def normalize(paper: dict[str, Any], source_type: str) -> dict[str, Any]:
    row = dict(paper)
    row["title"] = clean(row.get("title"))
    row["abstract"] = clean_abstract(row.get("abstract"))
    authors = row.get("authors")
    if isinstance(authors, str):
        authors = re.split(r"\s*(?:,|;|\band\b)\s*", authors)
    row["authors"] = [clean(item) for item in authors or [] if clean(item)] if isinstance(authors, list) else []
    raw_published = clean(row.get("published"))
    row["published"] = date_text(raw_published)
    if raw_published:
        precision = "day" if row["published"] else "month" if re.fullmatch(r"\d{4}-\d{2}", raw_published) else "year" if re.fullmatch(r"\d{4}", raw_published) else "unspecified"
        row.setdefault("published_precision", precision)
        row.setdefault("published_date_type", "source_reported")
        row["metadata"] = copy.deepcopy(row.get("metadata") or {})
        row["metadata"].setdefault("publication_dates", [{"kind": row["published_date_type"], "value": raw_published, "precision": precision, "source": row.get("url") or source_type}])
        if not row["published"]:
            row["metadata"]["published_raw"] = raw_published
    if not row.get("year") and row["published"]:
        row["year"] = int(row["published"][:4])
    elif not row.get("year") and re.fullmatch(r"\d{4}(?:-\d{2})?", raw_published):
        row["year"] = int(raw_published[:4])
    row["source_type"] = source_type
    row["identity"] = paper_identity(row)
    return row


def _days(start_date: str, end_date: str) -> list[str]:
    first = date.fromisoformat(start_date)
    last = date.fromisoformat(end_date)
    if first > last:
        raise ValueError("arXiv start_date must not be after end_date")
    return [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]


def _arxiv_day_cache_path(category: str, day: str) -> Path:
    return channel_for_spec({"type": "arxiv"}).metadata_partition_cache_path(category, day)


def _arxiv_page_stage_path(category: str, start_date: str, end_date: str, offset: int) -> Path:
    return channel_for_spec({"type": "arxiv"}).metadata_stage_path(category, start_date, end_date, offset)


def _biorxiv_day_cache_path(day: str) -> Path:
    return channel_for_spec({"type": "biorxiv"}).metadata_partition_cache_path(day)


def _biorxiv_page_stage_path(start_date: str, end_date: str, cursor: int) -> Path:
    return channel_for_spec({"type": "biorxiv"}).metadata_stage_path(start_date, end_date, cursor)


def _arxiv_month_chunks(days: list[str]) -> list[list[str]]:
    chunks: dict[str, list[str]] = {}
    for day in sorted(days):
        chunks.setdefault(day[:7], []).append(day)
    return list(chunks.values())


class _ArxivRangeTooLarge(RuntimeError):
    def __init__(self, total: int):
        super().__init__(f"arXiv range exposes {total} records")
        self.total = total


def _assert_complete_preprint_rows(
    rows: list[dict[str, Any]],
    *,
    source: str,
    expected_day: str | None = None,
    expected_category: str | None = None,
) -> None:
    channel = channel_for_spec({"type": source})
    required_fields = tuple(getattr(channel, "required_metadata_fields", ()))
    if rows:
        assert_required_metadata(source, rows, required_fields)
    invalid = []
    identities = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            invalid.append(f"<invalid-row-{index}>")
            identities.append(f"<invalid-row-{index}>")
            continue
        categories = row.get("categories") if isinstance(row.get("categories"), list) else []
        try:
            identifier = stable_hash(channel.fulltext_identity(row))
        except (KeyError, TypeError, ValueError):
            identifier = ""
        identities.append(identifier)
        if (
            not clean(row.get("title"))
            or not abstract_is_available_or_verified(row)
            or not row.get("authors")
            or not identifier
            or (expected_day and date_text(row.get("published")) != expected_day)
            or (expected_category and expected_category not in categories)
        ):
            invalid.append(clean(row.get("title")) or "<untitled>")
    duplicate_count = len(identities) - len(set(identities))
    if invalid or duplicate_count:
        raise RuntimeError(
            f"{source} metadata is incomplete: invalid_records={len(invalid)}, "
            f"duplicate_records={duplicate_count}, examples={invalid[:5]}"
        )


def validate_preprint_shard(
    payload: Any,
    *,
    source: str,
    day: str,
    category: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    channel = channel_for_spec({"type": source})
    if not isinstance(payload, dict) or not isinstance(payload.get("papers"), list):
        return False, {"reason": "missing_or_invalid_payload"}
    try:
        _assert_complete_preprint_rows(
            payload["papers"],
            source=source,
            expected_day=day,
            expected_category=category,
        )
    except RuntimeError as exc:
        return False, {"reason": "incomplete_paper_metadata", "message": str(exc)[:500]}
    valid, audit = channel.validate_cache(
        payload,
        {"day": day, "category": category},
    )
    return valid, audit


def _preprint_shard_valid(
    payload: Any,
    *,
    source: str,
    day: str,
    category: str | None = None,
) -> bool:
    return validate_preprint_shard(
        payload,
        source=source,
        day=day,
        category=category,
    )[0]


def _fetch_arxiv_category_range(category: str, start_date: str, end_date: str, *, reuse_staging: bool = True, stage_max_age_days: float = 1.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from .channels.arxiv import parse_atom_entries

    search_query = f"cat:{category} AND submittedDate:[{start_date.replace('-', '')}0000 TO {end_date.replace('-', '')}2359]"
    rows: list[dict[str, Any]] = []
    receipts = []
    page_size = 200
    total = None
    offset = 0
    while total is None or offset < total:
        stage_path = _arxiv_page_stage_path(category, start_date, end_date, offset)
        staged = read_json(stage_path, {})
        if reuse_staging and isinstance(staged, dict) and staged.get("schema_version") == 2 and _cache_fresh(staged, stage_max_age_days) and staged.get("query") == search_query and staged.get("offset") == offset and isinstance(staged.get("papers"), list):
            page_rows = [
                normalize(row, "arxiv")
                for row in staged["papers"]
                if isinstance(row, dict)
            ]
            staged_total = int(staged.get("server_total") or 0)
            if staged_total >= 10000:
                raise _ArxivRangeTooLarge(staged_total)
            if total is not None and total != staged_total:
                raise RuntimeError(f"arXiv staged page total changed for {category} {start_date}..{end_date}")
            total = staged_total
            _assert_complete_preprint_rows(page_rows, source="arxiv", expected_category=category)
            rows.extend(page_rows)
            receipts.append({"status": "staging_cache_hit", "offset": offset, "count": len(page_rows), "stage_path": str(stage_path)})
            offset += len(page_rows)
            if not page_rows:
                break
            continue
        response = get("https://export.arxiv.org/api/query", params={
            "search_query": search_query,
            "start": offset,
            "max_results": page_size,
            "sortBy": "submittedDate",
            "sortOrder": "ascending",
        }, timeout=120)
        receipts.append(receipt(response))
        response.raise_for_status()
        root = ET.fromstring(response.text)
        total_text = root.findtext(f"{{{OPENSEARCH_NS}}}totalResults")
        if total_text is None or not total_text.isdigit():
            raise RuntimeError("arXiv response lacks a valid totalResults")
        page_total = int(total_text)
        if page_total >= 10000:
            raise _ArxivRangeTooLarge(page_total)
        if total is not None and total != page_total:
            raise RuntimeError(f"arXiv totalResults changed during pagination for {category} {start_date}..{end_date}: {total} -> {page_total}")
        total = page_total
        page_rows = [normalize(row, "arxiv") for row in parse_atom_entries(root)]
        _assert_complete_preprint_rows(page_rows, source="arxiv", expected_category=category)
        write_json(stage_path, {"schema_version": 2, "query": search_query, "category": category, "start_date": start_date, "end_date": end_date, "offset": offset, "server_total": total, "papers": page_rows, "fetched_at": now_iso()})
        rows.extend(page_rows)
        offset += len(page_rows)
        if not page_rows:
            break
    if total is None or len(rows) != total:
        raise RuntimeError(f"arXiv exhaustive pagination failed for {category}: expected={total}, fetched={len(rows)}")
    return rows, {
        "status": "complete",
        "category": category,
        "query": search_query,
        "range_start": start_date,
        "range_end": end_date,
        "server_total": total,
        "fetched": len(rows),
        "exhausted": True,
        "truncated": False,
        "exhaustion_proof": "opensearch_total_results_reached",
        "requests": receipts,
    }


def _fetch_arxiv_safe_ranges(
    category: str, days: list[str], *, reuse_staging: bool = True, stage_max_age_days: float = 1.0
) -> list[tuple[list[dict[str, Any]], dict[str, Any]]]:
    start_date, end_date = min(days), max(days)
    try:
        return [_fetch_arxiv_category_range(category, start_date, end_date, reuse_staging=reuse_staging, stage_max_age_days=stage_max_age_days)]
    except _ArxivRangeTooLarge as exc:
        stage_dir = _arxiv_page_stage_path(category, start_date, end_date, 0).parent
        if stage_dir.is_dir():
            shutil.rmtree(stage_dir)
        if len(days) == 1:
            raise RuntimeError(
                f"arXiv single-day shard is too large for safe exhaustive pagination: "
                f"{category} {days[0]} total={exc.total}"
            ) from exc
        midpoint = len(days) // 2
        return (
            _fetch_arxiv_safe_ranges(category, days[:midpoint], reuse_staging=reuse_staging, stage_max_age_days=stage_max_age_days)
            + _fetch_arxiv_safe_ranges(category, days[midpoint:], reuse_staging=reuse_staging, stage_max_age_days=stage_max_age_days)
        )


def fetch_arxiv_cached(spec: dict[str, Any], *, policy: str, max_age_days: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    start_date = date_text(spec.get("start_date"))
    end_date = date_text(spec.get("end_date"))
    if not start_date or not end_date:
        raise ValueError("arXiv requires concrete start_date and end_date")
    days = _days(start_date, end_date)
    today = datetime.now(timezone.utc).date().isoformat()
    if end_date > today:
        raise ValueError("arXiv end_date cannot be in the future")
    categories = [clean(item) for item in spec.get("categories") or DEFAULT_ARXIV_AI_CATEGORIES if clean(item)]
    all_rows: list[dict[str, Any]] = []
    category_receipts = []
    for category in categories:
        cached_by_day: dict[str, dict[str, Any]] = {}
        missing = []
        for day in days:
            cache_path = _arxiv_day_cache_path(category, day)
            payload = read_json(cache_path, {})
            usable = (
                day < today
                and _preprint_shard_valid(payload, source="arxiv", day=day, category=category)
                and payload.get("complete") is True
                and payload.get("provisional") is not True
                and (policy == "only" or _cache_fresh(payload, max_age_days))
            )
            if policy == "refresh" or not usable:
                missing.append(day)
            else:
                cached_by_day[day] = payload
        if missing:
            if policy == "only":
                raise FileNotFoundError(f"Missing usable arXiv day shards for {category}: {len(missing)}")
            chunk_receipts = []
            for chunk_days in _arxiv_month_chunks(missing):
                fetched: list[dict[str, Any]] = []
                safe_ranges = _fetch_arxiv_safe_ranges(category, chunk_days, reuse_staging=policy != "refresh", stage_max_age_days=min(max_age_days, 1.0))
                for range_rows, _ in safe_ranges:
                    fetched.extend(range_rows)
                partitioned = {day: [] for day in chunk_days}
                for row in fetched:
                    published = date_text(row.get("published"))
                    if published in partitioned:
                        partitioned[published].append(normalize(row, "arxiv"))
                for day in chunk_days:
                    _assert_complete_preprint_rows(
                        partitioned[day],
                        source="arxiv",
                        expected_day=day,
                        expected_category=category,
                    )
                    closed_day = day < today
                    payload = {
                        "schema_version": channel_for_spec({"type": "arxiv"}).metadata_schema,
                        "source": "arxiv",
                        "category": category,
                        "date": day,
                        "fetched_at": now_iso(),
                        "complete": closed_day,
                        "provisional": not closed_day,
                        "temporal_status": "closed_day" if closed_day else "open_current_or_future_day",
                        "papers": partitioned[day],
                        "exhausted": True,
                        "truncated": False,
                        "range_exhaustion_proof": "all_safe_subranges_reached_opensearch_total",
                        "range_start": min(chunk_days),
                        "range_end": max(chunk_days),
                    }
                    write_json(_arxiv_day_cache_path(category, day), payload)
                    cached_by_day[day] = payload
                for _, crawl_receipt in safe_ranges:
                    stage_dir = _arxiv_page_stage_path(
                        category,
                        crawl_receipt["range_start"],
                        crawl_receipt["range_end"],
                        0,
                    ).parent
                    if stage_dir.is_dir():
                        shutil.rmtree(stage_dir)
                chunk_receipts.append({
                    "status": "complete",
                    "category": category,
                    "server_total": sum(int(item.get("server_total") or 0) for _, item in safe_ranges),
                    "fetched": len(fetched),
                    "requests": [request for _, item in safe_ranges for request in item.get("requests") or []],
                    "exhausted": True,
                    "truncated": False,
                    "exhaustion_proof": "all_safe_subranges_reached_opensearch_total",
                    "subrange_count": len(safe_ranges),
                    "day_shards_written": len(chunk_days),
                })
            category_provisional_days = [day for day in days if day >= today]
            category_receipts.append({
                "status": "complete",
                "category": category,
                "cache_status": "refreshed",
                "day_shards_written": len(missing),
                "chunks": chunk_receipts,
                "server_total": sum(int(item.get("server_total") or 0) for item in chunk_receipts),
                "fetched": sum(int(item.get("fetched") or 0) for item in chunk_receipts),
                "requests": sum(len(item.get("requests") or []) for item in chunk_receipts),
                "exhausted": True,
                "truncated": False,
                "exhaustion_proof": "all_month_chunks_reached_opensearch_total",
                "snapshot_exhaustion_proof": "all_month_chunks_reached_opensearch_total",
                "closed_day_shards": sum(day < today for day in days),
                "provisional_days": category_provisional_days,
            })
        else:
            category_receipts.append({"status": "complete", "category": category, "cache_status": "hit", "day_shards": len(days), "closed_day_shards": len(days), "provisional_days": [], "exhausted": True, "truncated": False, "exhaustion_proof": "all_closed_daily_shards_complete"})
        for day in days:
            all_rows.extend(cached_by_day[day].get("papers") or [])
    deduplicated = deduplicate(all_rows)
    provisional_days = [day for day in days if day >= today]
    return deduplicated, {
        "status": "complete",
        "coverage_scope": "snapshot" if provisional_days else "closed_days",
        "snapshot_as_of": now_iso(),
        "cache_status": "hit" if all(item.get("cache_status") == "hit" for item in category_receipts) else "refreshed",
        "cache_layout": "metadata/arxiv/<category>/<YYYY-MM-DD>.json",
        "categories": categories,
        "start_date": start_date,
        "end_date": end_date,
        "day_count": len(days),
        "category_day_shards": len(categories) * len(days),
        "raw_count": len(all_rows),
        "count": len(deduplicated),
        "exhausted": True,
        "truncated": False,
        "exhaustion_proof": "all_closed_category_days_complete" if not provisional_days else "all_requested_category_day_snapshots_reached_opensearch_total",
        "snapshot_exhaustion_proof": "all_requested_category_day_snapshots_reached_opensearch_total",
        "closed_days_complete": all(int(item.get("closed_day_shards") or 0) == sum(day < today for day in days) for item in category_receipts),
        "provisional_days": provisional_days,
        "ignored_task_queries": [clean(item) for item in spec.get("queries") or [] if clean(item)],
        "category_receipts": category_receipts,
    }


def _biorxiv_item(item: dict[str, Any]) -> dict[str, Any]:
    doi = clean(item.get("doi"))
    version = clean(item.get("version") or "1")
    return normalize({
        "title": clean(item.get("title")),
        "abstract": clean(item.get("abstract")),
        "authors": _biorxiv_authors(item.get("authors")),
        "published": date_text(item.get("date")),
        "published_date_type": "preprint_version_posted",
        "url": f"https://www.biorxiv.org/content/{doi}v{version}",
        "pdf_url": f"https://www.biorxiv.org/content/{doi}v{version}.full.pdf",
        "venue": "bioRxiv",
        "category": clean(item.get("category")),
        "version": version,
        "identifiers": {
            "doi": doi, "biorxiv_version": version,
            "published_doi": clean(item.get("published")) if clean(item.get("published")).startswith("10.") else "",
        },
        "metadata": {"is_preprint": True, "publication_link": clean(item.get("published")), "jats_xml_url": clean(item.get("jatsxml"))},
    }, "biorxiv")


def _fetch_biorxiv_range(start_date: str, end_date: str, *, reuse_staging: bool = True, stage_max_age_days: float = 1.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        return _fetch_biorxiv_range_once(start_date, end_date, reuse_staging=reuse_staging, stage_max_age_days=stage_max_age_days)
    except RuntimeError as exc:
        if "total changed during pagination" not in str(exc):
            raise
        rows, proof = _fetch_biorxiv_range_once(start_date, end_date, reuse_staging=False, stage_max_age_days=stage_max_age_days)
        proof["snapshot_restart"] = {"attempts": 1, "reason": str(exc)}
        return rows, proof


def _fetch_biorxiv_range_once(start_date: str, end_date: str, *, reuse_staging: bool = True, stage_max_age_days: float = 1.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    receipts = []
    cursor = 0
    server_total: int | None = None
    exhausted = False
    while True:
        stage_path = _biorxiv_page_stage_path(start_date, end_date, cursor)
        staged = read_json(stage_path, {})
        if reuse_staging and isinstance(staged, dict) and staged.get("schema_version") == 2 and _cache_fresh(staged, stage_max_age_days) and staged.get("start_date") == start_date and staged.get("end_date") == end_date and staged.get("cursor") == cursor and isinstance(staged.get("collection"), list):
            collection = staged["collection"]
            page_total = staged.get("server_total")
            page_receipt = staged.get("request_receipt") or {"status": "staged"}
        else:
            response = get(f"https://api.biorxiv.org/details/biorxiv/{start_date}/{end_date}/{cursor}/json")
            page_receipt = receipt(response)
            response.raise_for_status()
            payload = response.json()
            collection = payload.get("collection") if isinstance(payload, dict) else []
            messages = payload.get("messages") if isinstance(payload, dict) else []
            message = messages[0] if isinstance(messages, list) and messages and isinstance(messages[0], dict) else {}
            api_status = clean(message.get("status")).lower()
            if api_status == "no posts found" and collection == [] and cursor == 0:
                page_total = 0  # Official empty-range response has no total field.
            elif api_status != "ok" or not str(message.get("total", "")).isdigit():
                raise RuntimeError(f"bioRxiv application error or missing total: {clean(message.get('status'))}")
            else:
                page_total = int(message["total"])
            if not isinstance(collection, list):
                raise RuntimeError(f"bioRxiv returned an invalid collection for {start_date}..{end_date} cursor={cursor}")
            write_json(stage_path, {"schema_version": 2, "start_date": start_date, "end_date": end_date, "cursor": cursor, "server_total": page_total, "collection": collection, "request_receipt": page_receipt, "fetched_at": now_iso()})
        receipts.append(page_receipt)
        if page_total is not None:
            page_total = int(page_total)
            if server_total is None:
                server_total = page_total
            elif page_total != server_total:
                raise RuntimeError(f"bioRxiv total changed during pagination: {server_total} -> {page_total}; reacquire the snapshot")
        if not isinstance(collection, list) or not collection:
            exhausted = True
            break
        for item in collection:
            if isinstance(item, dict):
                rows.append(_biorxiv_item(item))
        cursor += len(collection)
        if server_total is not None and cursor >= server_total:
            exhausted = True
            break
    if server_total is None or cursor != server_total or len(rows) != server_total:
        raise RuntimeError(f"bioRxiv exhaustive pagination failed for {start_date}..{end_date}: expected={server_total}, scanned={cursor}")
    _assert_complete_preprint_rows(rows, source="biorxiv")
    return rows, {
        "status": "complete",
        "requests": receipts,
        "count": len(rows),
        "server_total": server_total,
        "server_total_scanned": cursor,
        "exhausted": exhausted,
        "truncated": False,
        "next_cursor": None,
        "exhaustion_proof": "biorxiv_cursor_reached_server_total" if server_total is not None and cursor >= server_total else "biorxiv_empty_final_page",
    }


def _biorxiv_latest_versions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    for row in rows:
        normalized = normalize(row, "biorxiv")
        key = normalized["identity"]
        current = selected.get(key)
        try:
            version = int(clean(normalized.get("version") or "0"))
        except ValueError:
            version = 0
        try:
            current_version = int(clean((current or {}).get("version") or "0"))
        except ValueError:
            current_version = 0
        if current is None or (version, clean(normalized.get("published")), len(clean(normalized.get("abstract")))) > (current_version, clean(current.get("published")), len(clean(current.get("abstract")))):
            selected[key] = normalized
    return list(selected.values())


def fetch_biorxiv_cached(spec: dict[str, Any], *, policy: str, max_age_days: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    start_date = date_text(spec.get("start_date"))
    end_date = date_text(spec.get("end_date"))
    if not start_date or not end_date:
        raise ValueError("bioRxiv requires concrete start_date and end_date")
    days = _days(start_date, end_date)
    today_date = datetime.now(timezone.utc).date()
    today = today_date.isoformat()
    if end_date > today:
        raise ValueError("bioRxiv end_date cannot be in the future")
    recent_cutoff = (today_date - timedelta(days=BIORXIV_RECHECK_DAYS)).isoformat()
    cached_by_day: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for day in days:
        cache_path = _biorxiv_day_cache_path(day)
        payload = read_json(cache_path, {})
        proven = (
            _preprint_shard_valid(payload, source="biorxiv", day=day)
            and payload.get("complete") is True
            and payload.get("provisional") is not True
            and payload.get("exhausted") is True
            and payload.get("truncated") is False
            and bool(payload.get("exhaustion_proof"))
        )
        recent_fresh = _cache_fresh(payload, min(max_age_days, BIORXIV_RECHECK_MAX_AGE_DAYS) if day >= recent_cutoff else max_age_days)
        usable = day < today and proven and (policy == "only" or recent_fresh)
        if policy == "refresh" or not usable:
            missing.append(day)
        else:
            cached_by_day[day] = payload
    chunk_receipts: list[dict[str, Any]] = []
    if missing:
        if policy == "only":
            raise FileNotFoundError(f"Missing usable bioRxiv day shards: {len(missing)}")
        for chunk_days in _arxiv_month_chunks(missing):
            chunk_start, chunk_end = min(chunk_days), max(chunk_days)
            fetched, crawl_receipt = _fetch_biorxiv_range(chunk_start, chunk_end, reuse_staging=policy != "refresh", stage_max_age_days=min(max_age_days, 1.0))
            partitioned = {day: [] for day in chunk_days}
            for row in fetched:
                published = date_text(row.get("published"))
                if published in partitioned:
                    partitioned[published].append(row)
            for day in chunk_days:
                _assert_complete_preprint_rows(
                    partitioned[day],
                    source="biorxiv",
                    expected_day=day,
                )
                closed_day = day < today
                payload = {
                    "schema_version": channel_for_spec({"type": "biorxiv"}).metadata_schema,
                    "source": "biorxiv",
                    "date": day,
                    "fetched_at": now_iso(),
                    "complete": closed_day,
                    "provisional": not closed_day,
                    "temporal_status": "closed_day" if closed_day else "open_current_or_future_day",
                    "server_total": len(partitioned[day]),
                    "exhausted": True,
                    "truncated": False,
                    "exhaustion_proof": crawl_receipt["exhaustion_proof"],
                    "range_start": chunk_start,
                    "range_end": chunk_end,
                    "papers": partitioned[day],
                }
                write_json(_biorxiv_day_cache_path(day), payload)
                cached_by_day[day] = payload
            stage_dir = _biorxiv_page_stage_path(chunk_start, chunk_end, 0).parent
            if stage_dir.is_dir():
                shutil.rmtree(stage_dir)
            chunk_receipts.append({**crawl_receipt, "day_shards_written": len(chunk_days)})
    rows = [paper for day in days for paper in (cached_by_day[day].get("papers") or [])]
    selected = _biorxiv_latest_versions(rows)
    server_total = sum(int(cached_by_day[day].get("server_total") or 0) for day in days)
    provisional_days = [day for day in days if day >= today]
    return selected, {
        "status": "complete",
        "coverage_scope": "snapshot" if provisional_days else "closed_days",
        "snapshot_as_of": now_iso(),
        "cache_layout": "metadata/biorxiv/<YYYY-MM-DD>.json",
        "start_date": start_date,
        "end_date": end_date,
        "day_count": len(days),
        "day_shards": len(days),
        "cache_status": "refreshed" if missing else "hit",
        "day_shards_written": len(missing),
        "raw_count": len(rows),
        "count": len(selected),
        "server_total": server_total,
        "server_total_scanned": len(rows),
        "exhausted": True,
        "truncated": False,
        "next_cursor": None,
        "exhaustion_proof": "all_closed_days_complete" if not provisional_days else "all_requested_day_snapshots_reached_biorxiv_server_total",
        "snapshot_exhaustion_proof": "all_requested_day_snapshots_reached_biorxiv_server_total",
        "closed_days_complete": all(day >= today or cached_by_day[day].get("complete") is True for day in days),
        "provisional_days": provisional_days,
        "recheck_days": BIORXIV_RECHECK_DAYS,
        "recheck_max_age_days": BIORXIV_RECHECK_MAX_AGE_DAYS,
        "ignored_task_queries": [clean(item) for item in spec.get("queries") or [] if clean(item)],
        "ignored_task_categories": [clean(item) for item in spec.get("categories") or [] if clean(item)],
        "chunks": chunk_receipts,
    }


SUPPORTED_SOURCE_TYPES = {"venue", "arxiv", "biorxiv", "europepmc", "openreview_submissions", "journal"}

WORKFLOW_MODES = {"comprehensive", "focused", "incremental", "metadata_only"}
STOP_AFTER_STAGES = {"metadata", "shortlist", "fulltext", "reading", "recommendation"}
READING_PREFERENCES = {"auto", "codex", "external_claude", "codex_fast"}


def _validated_workflow(plan: dict[str, Any], request_scope: dict[str, Any]) -> dict[str, Any]:
    raw = plan.get("workflow")
    if raw is None:
        mode = "comprehensive" if not request_scope["user_specified_time"] and not request_scope["user_specified_channels"] else "focused"
        raw = {"mode": mode}
    if not isinstance(raw, dict):
        raise ValueError("workflow must be an object when provided")
    mode = clean(raw.get("mode") or "comprehensive").lower()
    if mode not in WORKFLOW_MODES:
        raise ValueError(f"workflow.mode must be one of {sorted(WORKFLOW_MODES)}")
    default_stop_after = METADATA_ONLY_PROFILE["stop_after"] if mode == "metadata_only" else COMPREHENSIVE_PROFILE["stop_after"]
    stop_after = clean(raw.get("stop_after") or default_stop_after).lower()
    if stop_after not in STOP_AFTER_STAGES:
        raise ValueError(f"workflow.stop_after must be one of {sorted(STOP_AFTER_STAGES)}")
    reading = clean(raw.get("reading_preference") or DEFAULT_READING_PREFERENCE).lower()
    if reading not in READING_PREFERENCES:
        raise ValueError(f"workflow.reading_preference must be one of {sorted(READING_PREFERENCES)}")
    if reading in {"codex", "codex_fast", "auto"} and raw.get("user_disabled_claude") is True:
        preference_scope = clean(raw.get("reading_preference_scope") or "conversation").lower()
        if preference_scope not in {"conversation", "current_turn"}:
            raise ValueError("workflow.reading_preference_scope must be conversation or current_turn")
        raw = {
            **raw,
            "reading_preference_scope": preference_scope,
            "conversation_reading_preference_locked": raw.get("conversation_reading_preference_locked", preference_scope == "conversation"),
        }
    rationale = clean(raw.get("rationale"))
    question = clean(raw.get("research_question") or plan.get("research_question"))
    if not rationale or not question:
        raise ValueError("workflow requires research_question and workflow.rationale")
    normalized = {**raw, "mode": mode, "research_question": question, "rationale": rationale, "stop_after": stop_after, "reading_preference": reading}
    for key in ("shortlist_target", "final_target"):
        if key in normalized:
            try:
                value = int(normalized[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"workflow.{key} must be a positive integer") from exc
            if value < 1:
                raise ValueError(f"workflow.{key} must be a positive integer")
            normalized[key] = value
    return normalized


def _decision_channel_ids(value: Any) -> set[str]:
    text = clean(value)
    candidates = {canonical(text)}
    candidates.update(canonical(token) for token in re.findall(r"[A-Za-z0-9]+", text))
    return {item for item in candidates if item in ALL_IDS}


def validate_plan(plan: Any) -> dict[str, Any]:
    if not isinstance(plan, dict) or not isinstance(plan.get("sources"), list) or not plan["sources"]:
        raise ValueError("Plan requires a non-empty sources array")
    request_scope = plan.get("request_scope")
    if not isinstance(request_scope, dict) or not isinstance(request_scope.get("user_specified_time"), bool) or not isinstance(request_scope.get("user_specified_channels"), bool):
        raise ValueError("Plan requires request_scope with boolean user_specified_time and user_specified_channels")
    as_of = date_text(request_scope.get("as_of_date"))
    if not as_of:
        raise ValueError("Plan requires request_scope.as_of_date as a concrete ISO date")
    request_scope["as_of_date"] = as_of
    workflow = _validated_workflow(plan, request_scope)
    plan["workflow"] = workflow
    decisions = plan.get("channel_decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("Plan requires channel_decisions")
    included_channels: set[str] = set()
    excluded_channels: set[str] = set()
    for index, decision in enumerate(decisions):
        if not isinstance(decision, dict) or clean(decision.get("decision")).lower() not in {"include", "exclude"} or not clean(decision.get("channel")) or not clean(decision.get("reason")):
            raise ValueError(f"channel_decisions[{index}] requires channel, include/exclude decision, and reason")
        channel_ids = _decision_channel_ids(decision.get("channel"))
        if clean(decision.get("decision")).lower() == "include" and not channel_ids:
            raise ValueError(f"channel_decisions[{index}] includes an unsupported channel")
        target = included_channels if clean(decision.get("decision")).lower() == "include" else excluded_channels
        target.update(channel_ids)
    selected_channels: set[str] = set()
    for index, source in enumerate(plan["sources"]):
        if not isinstance(source, dict) or clean(source.get("type")).lower() not in SUPPORTED_SOURCE_TYPES:
            raise ValueError(f"sources[{index}] has unsupported type")
        kind = clean(source.get("type")).lower()
        selected_channel = canonical(source.get("venue_id") or source.get("venue")) if kind == "venue" else kind
        if selected_channel not in ALL_IDS or (kind == "venue" and selected_channel in {"arxiv", "biorxiv", "europepmc", "openreview_submissions", "journal"}):
            raise ValueError(f"sources[{index}] has an unregistered channel")
        selected_channels.add(selected_channel)
        if kind in {"arxiv", "biorxiv", "europepmc", "journal"} and (not date_text(source.get("start_date")) or not date_text(source.get("end_date"))):
            raise ValueError(f"sources[{index}] {kind} requires concrete start_date and end_date")
        if kind in {"arxiv", "biorxiv", "europepmc", "journal"} and any(key in source for key in ("limit", "max_results", "sample_limit")):
            raise ValueError(f"sources[{index}] {kind} cannot use a result limit; every selected date shard must be complete")
        if kind in {"arxiv", "biorxiv", "europepmc", "journal"}:
            source["start_date"] = date_text(source["start_date"])
            source["end_date"] = date_text(source["end_date"])
            if source["start_date"] > source["end_date"] or source["end_date"] > datetime.now(timezone.utc).date().isoformat():
                raise ValueError(f"sources[{index}] requires an ordered date range ending no later than today (UTC)")
        if kind == "openreview_submissions":
            from .channels.openreview_submissions import scope
            scope(source)
        if kind == "journal":
            from .channels.journal import scope
            scope(source)
        if kind == "europepmc":
            from .channels.europepmc import search_query
            search_query(source)
        if kind == "arxiv":
            if source.get("date_field", "submitted") not in {"submitted", "updated"}:
                raise ValueError("arXiv date_field must be submitted or updated")
            if clean(source.get("query")) or source.get("date_field") == "updated":
                from .channels.arxiv import query_scope
                query_scope(source)
        if kind == "venue":
            if workflow.get("allow_partial_sources") is True:
                source["allow_metadata_gaps"] = True
            if len(source.get("years") or []) != 1:
                raise ValueError(f"sources[{index}] venue requires exactly one resolved year")
            if source.get("complete_catalog") is not True:
                raise ValueError(f"sources[{index}] venue must set complete_catalog=true")
            if source.get("require_complete_abstracts") is False and not source.get("allow_metadata_gaps"):
                raise ValueError(
                    f"sources[{index}] venue cannot disable abstracts; every formal conference record must have a real abstract or structured proof that its official sources publish none"
                )
            source["require_complete_abstracts"] = not bool(source.get("allow_metadata_gaps"))
            if any(key in source for key in ("limit", "max_results", "sample_limit")):
                raise ValueError(f"sources[{index}] venue cannot use a result limit; conference metadata must be complete")
            if any(source.get(key) for key in ("queries", "categories", "tracks")):
                raise ValueError(f"sources[{index}] venue cannot apply topic/category/track filters during acquisition")
            if "minimum_catalog_records" in source:
                raise ValueError(
                    f"sources[{index}].minimum_catalog_records is unsupported; "
                    "catalog completeness must come from the owning channel's structured exhaustion evidence"
                )
    for channel_id in sorted(selected_channels):
        if channel_id not in included_channels:
            raise ValueError(f"Selected source {channel_id} requires a matching include decision")
        if channel_id in excluded_channels:
            raise ValueError(f"Selected source {channel_id} conflicts with an exclude decision")
    for channel_id in sorted(included_channels - selected_channels):
        raise ValueError(f"Included channel {channel_id} requires a matching source")
    return plan


def _cache_fresh(payload: dict[str, Any], max_age_days: float) -> bool:
    try:
        stamp = datetime.fromisoformat(str(payload.get("fetched_at") or "").replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (ValueError, TypeError):
        return False
    return 0 <= age <= max(0.0, max_age_days) * 86400


def _source_cache_path(spec: dict[str, Any], cache_key: str) -> Path:
    kind = re.sub(r"[^a-z0-9._-]+", "_", clean(spec.get("type")).lower()) or "unknown"
    if kind == "venue":
        return channel_for_spec(spec).metadata_cache_path(spec)
    start = date_text(spec.get("start_date")) or "undated"
    end = date_text(spec.get("end_date")) or "undated"
    return METADATA_CACHE_ROOT / kind / f"{start}_{end}_{cache_key[:12]}.json"


def fetch_source(spec: dict[str, Any], *, policy: str, max_age_days: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    kind = clean(spec.get("type")).lower()
    if kind not in SUPPORTED_SOURCE_TYPES:
        raise ValueError(f"Unsupported metadata source type: {kind}")
    if kind != "venue":
        channel = channel_for_spec(spec)
        papers, source_receipt = channel.fetch_metadata({
            **spec,
            "_cache_policy": policy,
            "_metadata_cache_max_age_days": max_age_days,
        })
        if papers:
            assert_required_metadata(kind, papers, tuple(channel.required_metadata_fields))
        source_receipt["required_metadata_fields"] = list(channel.required_metadata_fields)
        return papers, {
            "status": "cache_hit" if source_receipt.get("cache_status") == "hit" else "cache_miss",
            "count": len(papers),
            **({"cache_path": source_receipt["cache_path"]} if source_receipt.get("cache_path") else {}),
            "details": source_receipt,
        }
    channel = channel_for_spec(spec)
    selected_cache: dict[str, Any] = {}

    def fetch_exact(runtime_spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        candidate_spec = {
            key: value for key, value in runtime_spec.items()
            if not str(key).startswith("_")
        }
        candidate_key = stable_hash(candidate_spec)
        candidate_path = channel.metadata_cache_path(candidate_spec)
        if policy in {"reuse", "only"}:
            candidate_payload = read_json(candidate_path, {})
            usable = (
                isinstance(candidate_payload, dict)
                and bool(candidate_payload.get("papers"))
                and (policy == "only" or _cache_fresh(candidate_payload, max_age_days))
                and channel.validate_cache(candidate_payload, candidate_spec)[0]
            )
            if usable:
                selected_cache.clear()
                selected_cache.update({
                    "path": candidate_path,
                    "payload": candidate_payload,
                    "spec": candidate_spec,
                })
                cached_receipt = candidate_payload.get("receipt")
                return candidate_payload["papers"], dict(cached_receipt) if isinstance(cached_receipt, dict) else {}
        if policy == "only":
            raise FileNotFoundError(f"No usable metadata cache for source {candidate_key}")
        selected_cache.clear()
        return channel.metadata.fetcher({**runtime_spec,"_cache_policy":policy,"_metadata_cache_max_age_days":max_age_days})

    papers, source_receipt = channel.fetch_metadata(spec, fetch_exact=fetch_exact)
    allow_partial = spec.get("allow_metadata_gaps") is True
    if source_receipt.get("complete_catalog") is not True and not allow_partial:
        raise RuntimeError("Venue adapter did not prove complete-catalog acquisition")
    effective_years = [int(value) for value in source_receipt.get("effective_years") or []]
    if len(effective_years) != 1:
        raise RuntimeError("Venue adapter did not bind exactly one effective year")
    effective_spec = {**spec, "years": effective_years}
    cache_path = channel.metadata_cache_path(effective_spec)
    if selected_cache:
        if channel.id == "icml":
            from .channels.icml import clean_paper_links
            papers = [clean_paper_links(row) for row in papers]
        cached_payload = selected_cache["payload"]
        return papers, {
            "status": "cache_hit",
            "cache_path": str(selected_cache["path"]),
            "fetched_at": cached_payload.get("fetched_at"),
            "count": len(papers),
            "details": source_receipt,
        }
    normalized = [normalize(item, kind) for item in papers if isinstance(item, dict) and clean(item.get("title"))]
    payload = {
        "schema_version": channel.metadata_schema,
        "channel": channel.id,
        "cache_key": stable_hash(effective_spec),
        "source": effective_spec,
        "fetched_at": now_iso(),
        "papers": normalized,
        "receipt": source_receipt,
    }
    complete, audit = channel.validate_cache(payload, effective_spec)
    if not complete:
        # These adapters can exhaust a DOI-bound secondary index without
        # establishing publisher-wide coverage. Retain the verified records
        # only when the plan permits gaps; never promote this to a full cache.
        evidence = source_receipt.get("catalog_completion_evidence") or {}
        verified_partial = (
            allow_partial
            and source_receipt.get("status") == "partial"
            and source_receipt.get("complete_catalog") is False
            and source_receipt.get("publisher_catalog_complete") is False
            and evidence.get("kind") in {"crossref_registered_proceedings", "historical_acm_dblp_proceedings"}
            and source_receipt.get("exhausted") is True
            and source_receipt.get("truncated") is False
            and bool(source_receipt.get("exhaustion_proof"))
            and bool(clean(source_receipt.get("coverage_scope")))
            and all(audit.get(key) is True for key in (
                "source_binding_ok", "cache_key_ok", "payload_binding_ok", "row_binding_ok",
                "receipt_binding_ok", "adapter_ok", "catalog_completion_evidence_ok", "metadata_completeness_ok",
            ))
        )
        if verified_partial:
            source_receipt.update(metadata_audit=audit, cache_write="skipped_incomplete_catalog")
            return normalized, {"status": "not_cached_partial", "fetched_at": payload["fetched_at"],
                                "count": len(normalized), "details": source_receipt}
        raise RuntimeError(
            "Conference metadata cannot be cached until its source, year, "
            f"catalog size, identities, and abstracts are proven: {audit}"
        )
    source_receipt["metadata_audit"] = audit
    write_json(cache_path, payload)
    return normalized, {"status": "cache_miss", "cache_path": str(cache_path), "fetched_at": payload["fetched_at"], "count": len(normalized), "details": source_receipt}


def deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge duplicate records, retaining status evidence and version boundaries.

    Titles alone do not establish identity. A shared stable identifier may join
    a DOI record to a PMC-only record, but contradictory identifiers never do.
    The selected version's title/abstract are kept together, not spliced.
    """
    def preference(row: dict[str, Any]) -> tuple[int, int, int]:
        kind = clean(row.get("source_type") or row.get("channel")).lower()
        ids = row.get("identifiers") or {}
        version = clean(ids.get("biorxiv_version"))
        if ids.get("arxiv_versioned_id"):
            match = re.search(r"v(\d+)$", clean(ids["arxiv_versioned_id"]))
            version = match.group(1) if match else ""
        return (3 if kind == "venue" else 2 if kind in {"arxiv", "biorxiv"} else 1, int(version) if version.isdigit() else 0, len(clean(row.get("abstract"))))

    def aliases(row):
        ids = row.get("identifiers") or {}
        kind = clean(row.get("source_type") or row.get("channel")).lower()
        if kind == "openreview_submissions" and clean(ids.get("openreview_id")):
            return {("submission", clean(ids.get("openreview_id")))}
        if kind == "arxiv" and clean(ids.get("arxiv_id")):
            return {("arxiv", clean(ids.get("arxiv_id")).lower())}
        values = {(key, clean(ids.get(key)).lower()) for key in ("doi", "pmcid", "pmid", "europepmc_id") if clean(ids.get(key))}
        # A known identity still supports old normalized records with few IDs.
        values = values or {("identity", clean(row.get("identity")))}
        if kind in {"arxiv", "openreview_submissions"}:
            return {(kind + "_" + key, value) for key, value in values}
        if _preprint_record(row):
            return {("preprint_" + key, value) for key, value in values}
        return values

    def identifiers(row):
        ids = row.get("identifiers") or {}
        return tuple(clean(ids.get(k)) if k == "openreview_id" else clean(ids.get(k)).lower()
                     for k in ("doi", "pmcid", "pmid", "arxiv_id", "openreview_id"))

    def union(values):
        found = {}
        for value in values:
            found.setdefault(json.dumps(value, sort_keys=True, ensure_ascii=False), copy.deepcopy(value))
        return list(found.values())

    def combine(left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            out = copy.deepcopy(left)
            for key, value in right.items():
                out[key] = combine(out[key], value) if key in out else copy.deepcopy(value)
            return out
        if isinstance(left, list) and isinstance(right, list):
            return union(left + right)
        return copy.deepcopy(left if left not in (None, "", [], {}) else right)

    def evidence_source(row):
        meta = row.get("metadata") or {}
        return {"channel": row.get("channel") or row.get("source_type"), "url": row.get("url", ""),
                "identifiers": copy.deepcopy(row.get("identifiers") or {}),
                "published": row.get("published", ""), "updated": row.get("updated", ""),
                "metadata": {k: copy.deepcopy(meta[k]) for k in ("is_retracted", "corrections", "versions", "relations", "updates", "publication_types", "publication_dates", "publication_status", "article_type_evidence", "cited_by_count", "citation_source") if k in meta}}

    def merge(left, right):
        preferred, other = (right, left) if preference(right) > preference(left) else (left, right)
        left_index = clean((left.get("identifiers") or {}).get("europepmc_id"))
        right_index = clean((right.get("identifiers") or {}).get("europepmc_id"))
        if (left_index and left_index == right_index
                and all(clean(row.get("source_type") or row.get("channel")).lower() == "europepmc" for row in (left, right))):
            # Overlapping query caches may contain different snapshots of the
            # same indexed record. Its version/revision outranks abstract length;
            # version numbers from distinct index records are not comparable.
            def snapshot_preference(row):
                version = clean(row.get("version"))
                return (int(version) if version.isdigit() else 0,
                        date_text(row.get("updated")), len(clean(row.get("abstract"))))
            preferred, other = (right, left) if snapshot_preference(right) > snapshot_preference(left) else (left, right)
        out = copy.deepcopy(preferred)
        out["identifiers"] = combine(preferred.get("identifiers") or {}, other.get("identifiers") or {})
        a, b = preferred.get("metadata") or {}, other.get("metadata") or {}
        out["metadata"] = copy.deepcopy(a)
        for field in ("corrections", "versions", "relations", "updates", "publication_types", "publication_dates", "related_versions", "author_affiliations", "identity_conflicts"):
            if field in b:
                out["metadata"][field] = combine(a.get(field), b[field])
        if not a.get("article_type_evidence") and b.get("article_type_evidence"):
            out["metadata"]["article_type_evidence"] = copy.deepcopy(b["article_type_evidence"])
        out["metadata"]["is_retracted"] = a.get("is_retracted") is True or b.get("is_retracted") is True
        if a.get("is_publication_notice") or b.get("is_publication_notice"):
            out["metadata"]["is_publication_notice"] = True
            out["metadata"]["publication_notice_type"] = a.get("publication_notice_type") or b.get("publication_notice_type")
        out["metadata"]["source_records"] = union((a.get("source_records") or [evidence_source(preferred)]) + (b.get("source_records") or [evidence_source(other)]))
        previous_ids = other.get("identifiers") or {}
        selected_ids = preferred.get("identifiers") or {}
        if any(previous_ids.get(key) and previous_ids.get(key) != selected_ids.get(key) for key in ("biorxiv_version", "arxiv_versioned_id")):
            out["metadata"]["related_versions"] = union((out["metadata"].get("related_versions") or []) + [{
                "relationship": "other_preprint_version", "identity": other.get("identity"),
                "identifiers": copy.deepcopy(previous_ids), "url": other.get("url", ""),
                "published": other.get("published", ""), "source": other.get("url", ""),
            }])
        routes = set(left.get("discovered_via") or []) | set(right.get("discovered_via") or [])
        routes.update(clean(item.get("channel") or item.get("source_type")) for item in (left, right))
        out["discovered_via"] = sorted(routes - {""})
        source_indices = set(left.get("discovery_source_indices") or []) | set(right.get("discovery_source_indices") or [])
        if source_indices:
            out["discovery_source_indices"] = sorted(source_indices)
        out["identity"] = paper_identity(out)
        return out

    # Resolve whole connected sets before attaching evidence. An identifier-only
    # record may point to incompatible papers discovered later in another source.
    parents = list(range(len(rows)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    owners = {}
    for i, row in enumerate(rows):
        for alias in aliases(row):
            parents[root(i)] = root(owners.setdefault(alias, i))
    components = {}
    for i, row in enumerate(rows):
        components.setdefault(root(i), []).append(row)

    result = []
    for records in components.values():
        if len(records) == 1:
            result.append(copy.deepcopy(records[0]))
            continue
        signatures = [identifiers(r) for r in records]
        conflict = any(len(set(column) - {""}) > 1 for column in zip(*signatures))
        partitions = {}
        for row, signature in zip(records, signatures):
            # In a conflicting component collapse only identical identifying
            # evidence. Retain incomplete records separately for inspection.
            key = (signature, frozenset(aliases(row))) if conflict else None
            if key in partitions:
                partitions[key] = merge(row, partitions[key])
            else:
                partitions[key] = copy.deepcopy(row)
        if conflict:
            choices = list(partitions.values())
            for row in choices:
                alternatives = [r for r in choices if r is not row and aliases(r) & aliases(row)]
                meta = row.setdefault("metadata", {})
                meta["identity_conflicts"] = union((meta.get("identity_conflicts") or []) + [
                    {"identity": r["identity"], "identifiers": r.get("identifiers", {})} for r in alternatives])
        result.extend(partitions.values())

    preprint_keys = {row["identity"] for row in result if _preprint_record(row)}
    for row in result:
        if row["identity"] in preprint_keys and not _preprint_record(row):
            row["identity"] = _publication_locator(row) or row["identity"]
    alias_identities: dict[tuple[str, str], set[str]] = {}
    for row in result:
        link_ids = aliases(row)
        # Relations from Europe PMC name the original source/ID, independent
        # of the publication-stage namespace used for merging.
        index_id = clean((row.get("identifiers") or {}).get("europepmc_id")).lower()
        if index_id:
            link_ids.add(("europepmc_id", index_id))
        for alias in link_ids:
            alias_identities.setdefault(alias, set()).add(row["identity"])
    for row in result:
        ids, meta = row.get("identifiers") or {}, row.setdefault("metadata", {})
        related = list(meta.get("related_versions") or [])
        published_doi = clean(ids.get("published_doi")).lower()
        if published_doi:
            related.append({"relationship": "published_as", "identity": "doi:" + published_doi, "source": row.get("url", "")})
        if clean(row.get("source_type") or row.get("channel")) == "arxiv" and clean(ids.get("doi")):
            related.append({"relationship": "journal_doi_reported_by_arxiv", "identity": "doi:" + clean(ids["doi"]).lower(), "source": row.get("url", "")})
        if related:
            for relation in related:
                identifier = clean(relation.get("identity"))
                kind, separator, value = identifier.partition(":")
                resolved = alias_identities.get((kind, value.lower()), set()) if separator else set()
                if len(resolved) == 1 and next(iter(resolved)) != identifier:
                    relation["indexed_identity"] = identifier
                    relation["identity"] = next(iter(resolved))
            meta["related_versions"] = union(related)
    return result


def catalog(query: str = "") -> dict[str, Any]:
    needle = clean(query).lower()
    venues = [
        item
        for item in catalog_entries()
        if not needle or needle in json.dumps(item).lower()
    ]
    return {
        "query": query,
        "count": len(venues),
        "venues": venues,
        "custom_venue_policy": (
            "Only registered channels are supported. Add a channel module and "
            "registry entry before using another venue."
        ),
    }
