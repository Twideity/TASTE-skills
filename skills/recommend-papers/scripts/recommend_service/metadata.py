from __future__ import annotations

import html
import hashlib
import json
import os
import shutil
import re
import xml.etree.ElementTree as ET
import calendar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .http import get, receipt
from .storage import (
    METADATA_CACHE_ROOT,
    now_iso,
    read_json,
    stable_hash,
    write_json,
)
from .channels import channel_for_spec
from .channels.registry import catalog_entries
from .channels.runtime import (
    abstract_is_real,
    assert_required_metadata,
    clean_abstract,
    required_metadata_audit,
)


ARXIV_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
DEFAULT_ARXIV_AI_CATEGORIES = ("cs.AI", "cs.LG", "stat.ML", "cs.CL", "cs.CV", "cs.IR", "cs.RO", "eess.SY", "cs.MA", "cs.NE")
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


def paper_identity(paper: dict[str, Any]) -> str:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    for key in ("doi", "arxiv_id", "openreview_id", "pmcid"):
        value = clean(identifiers.get(key) or paper.get(key)).lower()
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
    row["published"] = date_text(row.get("published"))
    if not row.get("year") and row["published"]:
        row["year"] = int(row["published"][:4])
    row["source_type"] = source_type
    row["identity"] = paper_identity(row)
    return row


def _arxiv_query(spec: dict[str, Any]) -> str:
    categories = [clean(item) for item in spec.get("categories") or DEFAULT_ARXIV_AI_CATEGORIES if clean(item)]
    return "(" + " OR ".join(f"cat:{item}" for item in categories) + ")"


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


def _arxiv_entry(entry: ET.Element) -> dict[str, Any]:
    published = date_text(entry.findtext("atom:published", default="", namespaces=ARXIV_NS))
    entry_url = clean(entry.findtext("atom:id", default="", namespaces=ARXIV_NS))
    versioned_id = entry_url.split("/abs/", 1)[-1].rstrip("/") if "/abs/" in entry_url else entry_url.rstrip("/").rsplit("/", 1)[-1]
    arxiv_id = re.sub(r"v\d+$", "", versioned_id, flags=re.I)
    links = {link.attrib.get("title") or link.attrib.get("rel") or "": link.attrib.get("href") or "" for link in entry.findall("atom:link", ARXIV_NS)}
    return normalize({
        "title": entry.findtext("atom:title", default="", namespaces=ARXIV_NS),
        "abstract": entry.findtext("atom:summary", default="", namespaces=ARXIV_NS),
        "authors": [author.findtext("atom:name", default="", namespaces=ARXIV_NS) for author in entry.findall("atom:author", ARXIV_NS)],
        "published": published,
        "url": entry_url,
        "pdf_url": links.get("pdf") or f"https://arxiv.org/pdf/{arxiv_id}",
        "venue": "arXiv",
        "categories": [item.attrib.get("term") for item in entry.findall("atom:category", ARXIV_NS) if item.attrib.get("term")],
        "identifiers": {
            "arxiv_id": arxiv_id,
            "arxiv_versioned_id": versioned_id,
            "doi": clean(entry.findtext("arxiv:doi", default="", namespaces=ARXIV_NS)),
        },
    }, "arxiv")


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
            or not abstract_is_real(row.get("abstract"))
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


def _preprint_shard_valid(
    payload: Any,
    *,
    source: str,
    day: str,
    category: str | None = None,
) -> bool:
    channel = channel_for_spec({"type": source})
    if not isinstance(payload, dict) or not isinstance(payload.get("papers"), list):
        return False
    try:
        _assert_complete_preprint_rows(
            payload["papers"],
            source=source,
            expected_day=day,
            expected_category=category,
        )
    except RuntimeError:
        return False
    valid, _audit = channel.validate_cache(
        payload,
        {"day": day, "category": category},
    )
    return valid


def _upgrade_selected_legacy_preprint_shard(
    payload: Any,
    *,
    source: str,
    day: str,
    category: str | None = None,
) -> dict[str, Any] | None:
    channel = channel_for_spec({"type": source})
    if not isinstance(payload, dict) or payload.get("schema_version") not in channel.legacy_metadata_schemas:
        return None
    legacy_schema = int(payload.get("schema_version") or 0)
    rows = payload.get("papers")
    if not isinstance(rows, list):
        return None
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        candidate = channel.upgrade_legacy_metadata_row(row)
        normalized.append(normalize(candidate, source))
    upgraded = {
        **payload,
        "schema_version": channel.metadata_schema,
        "papers": normalized,
        "upgraded_from_schema_version": legacy_schema,
        "upgraded_at": now_iso(),
    }
    if not _preprint_shard_valid(
        upgraded,
        source=source,
        day=day,
        category=category,
    ):
        return None
    return upgraded


def _fetch_arxiv_category_range(category: str, start_date: str, end_date: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    search_query = f"cat:{category} AND submittedDate:[{start_date.replace('-', '')}0000 TO {end_date.replace('-', '')}2359]"
    rows: list[dict[str, Any]] = []
    receipts = []
    page_size = 200
    total = None
    offset = 0
    while total is None or offset < total:
        stage_path = _arxiv_page_stage_path(category, start_date, end_date, offset)
        staged = read_json(stage_path, {})
        if isinstance(staged, dict) and staged.get("schema_version") == 1 and staged.get("query") == search_query and staged.get("offset") == offset and isinstance(staged.get("papers"), list):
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
        page_total = int(total_text or 0)
        if page_total >= 10000:
            raise _ArxivRangeTooLarge(page_total)
        if total is not None and total != page_total:
            raise RuntimeError(f"arXiv totalResults changed during pagination for {category} {start_date}..{end_date}: {total} -> {page_total}")
        total = page_total
        entries = root.findall("atom:entry", ARXIV_NS)
        page_rows = [_arxiv_entry(entry) for entry in entries]
        _assert_complete_preprint_rows(page_rows, source="arxiv", expected_category=category)
        write_json(stage_path, {"schema_version": 1, "query": search_query, "category": category, "start_date": start_date, "end_date": end_date, "offset": offset, "server_total": total, "papers": page_rows, "fetched_at": now_iso()})
        rows.extend(page_rows)
        offset += len(page_rows)
        if not entries:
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
    category: str, days: list[str]
) -> list[tuple[list[dict[str, Any]], dict[str, Any]]]:
    start_date, end_date = min(days), max(days)
    try:
        return [_fetch_arxiv_category_range(category, start_date, end_date)]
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
            _fetch_arxiv_safe_ranges(category, days[:midpoint])
            + _fetch_arxiv_safe_ranges(category, days[midpoint:])
        )


def fetch_arxiv_cached(spec: dict[str, Any], *, policy: str, max_age_days: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    start_date = date_text(spec.get("start_date"))
    end_date = date_text(spec.get("end_date"))
    if not start_date or not end_date:
        raise ValueError("arXiv requires concrete start_date and end_date")
    days = _days(start_date, end_date)
    today = date.today().isoformat()
    categories = [clean(item) for item in spec.get("categories") or DEFAULT_ARXIV_AI_CATEGORIES if clean(item)]
    all_rows: list[dict[str, Any]] = []
    category_receipts = []
    for category in categories:
        cached_by_day: dict[str, dict[str, Any]] = {}
        missing = []
        for day in days:
            cache_path = _arxiv_day_cache_path(category, day)
            payload = read_json(cache_path, {})
            if policy != "refresh":
                upgraded = _upgrade_selected_legacy_preprint_shard(
                    payload,
                    source="arxiv",
                    day=day,
                    category=category,
                )
                if upgraded is not None:
                    write_json(cache_path, upgraded)
                    payload = upgraded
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
                safe_ranges = _fetch_arxiv_safe_ranges(category, chunk_days)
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
                "status": "provisional" if category_provisional_days else "complete",
                "category": category,
                "cache_status": "refreshed",
                "day_shards_written": len(missing),
                "chunks": chunk_receipts,
                "server_total": sum(int(item.get("server_total") or 0) for item in chunk_receipts),
                "fetched": sum(int(item.get("fetched") or 0) for item in chunk_receipts),
                "requests": sum(len(item.get("requests") or []) for item in chunk_receipts),
                "exhausted": not category_provisional_days,
                "truncated": False,
                "exhaustion_proof": "all_month_chunks_reached_opensearch_total" if not category_provisional_days else "",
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
        "status": "provisional" if provisional_days else "complete",
        "cache_layout": "metadata/arxiv/<category>/<YYYY-MM-DD>.json",
        "categories": categories,
        "start_date": start_date,
        "end_date": end_date,
        "day_count": len(days),
        "category_day_shards": len(categories) * len(days),
        "raw_count": len(all_rows),
        "count": len(deduplicated),
        "exhausted": not provisional_days,
        "truncated": False,
        "exhaustion_proof": "all_closed_category_days_complete" if not provisional_days else "",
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
        "url": f"https://www.biorxiv.org/content/{doi}v{version}",
        "pdf_url": f"https://www.biorxiv.org/content/{doi}v{version}.full.pdf",
        "venue": "bioRxiv",
        "category": clean(item.get("category")),
        "version": version,
        "identifiers": {"doi": doi, "biorxiv_version": version},
    }, "biorxiv")


def _fetch_biorxiv_range(start_date: str, end_date: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    receipts = []
    cursor = 0
    server_total: int | None = None
    exhausted = False
    while True:
        stage_path = _biorxiv_page_stage_path(start_date, end_date, cursor)
        staged = read_json(stage_path, {})
        if isinstance(staged, dict) and staged.get("schema_version") == 1 and staged.get("start_date") == start_date and staged.get("end_date") == end_date and staged.get("cursor") == cursor and isinstance(staged.get("collection"), list):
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
            page_total = int((messages[0] if messages else {}).get("total") or 0) if isinstance(messages, list) else 0
            if not isinstance(collection, list):
                raise RuntimeError(f"bioRxiv returned an invalid collection for {start_date}..{end_date} cursor={cursor}")
            write_json(stage_path, {"schema_version": 1, "start_date": start_date, "end_date": end_date, "cursor": cursor, "server_total": page_total, "collection": collection, "request_receipt": page_receipt, "fetched_at": now_iso()})
        receipts.append(page_receipt)
        if page_total is not None:
            page_total = int(page_total)
            if server_total is None:
                server_total = page_total
            elif page_total != server_total:
                # A changing total is safe only when it grows while the source is still open.
                server_total = max(server_total, page_total)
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
    if server_total is not None and cursor < server_total:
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
    today_date = date.today()
    today = today_date.isoformat()
    recent_cutoff = (today_date - timedelta(days=BIORXIV_RECHECK_DAYS)).isoformat()
    cached_by_day: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for day in days:
        cache_path = _biorxiv_day_cache_path(day)
        payload = read_json(cache_path, {})
        if policy != "refresh":
            upgraded = _upgrade_selected_legacy_preprint_shard(
                payload,
                source="biorxiv",
                day=day,
            )
            if upgraded is not None:
                write_json(cache_path, upgraded)
                payload = upgraded
        proven = (
            _preprint_shard_valid(payload, source="biorxiv", day=day)
            and payload.get("complete") is True
            and payload.get("provisional") is not True
            and payload.get("exhausted") is True
            and payload.get("truncated") is False
            and bool(payload.get("exhaustion_proof"))
        )
        recent_fresh = day < recent_cutoff or _cache_fresh(payload, min(max_age_days, BIORXIV_RECHECK_MAX_AGE_DAYS))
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
            fetched, crawl_receipt = _fetch_biorxiv_range(chunk_start, chunk_end)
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
        "status": "provisional" if provisional_days else "complete",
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
        "exhausted": not provisional_days,
        "truncated": False,
        "next_cursor": None,
        "exhaustion_proof": "all_closed_days_complete" if not provisional_days else "",
        "snapshot_exhaustion_proof": "all_requested_day_snapshots_reached_biorxiv_server_total",
        "closed_days_complete": all(day >= today or cached_by_day[day].get("complete") is True for day in days),
        "provisional_days": provisional_days,
        "recheck_days": BIORXIV_RECHECK_DAYS,
        "recheck_max_age_days": BIORXIV_RECHECK_MAX_AGE_DAYS,
        "ignored_task_queries": [clean(item) for item in spec.get("queries") or [] if clean(item)],
        "ignored_task_categories": [clean(item) for item in spec.get("categories") or [] if clean(item)],
        "chunks": chunk_receipts,
    }


SUPPORTED_SOURCE_TYPES = {"venue", "arxiv", "biorxiv"}

WORKFLOW_MODES = {"comprehensive", "focused", "incremental", "metadata_only"}
STOP_AFTER_STAGES = {"metadata", "shortlist", "fulltext", "reading", "recommendation"}
READING_PREFERENCES = {"auto", "external_claude", "codex_fast"}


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
    stop_after = clean(raw.get("stop_after") or ("metadata" if mode == "metadata_only" else "recommendation")).lower()
    if stop_after not in STOP_AFTER_STAGES:
        raise ValueError(f"workflow.stop_after must be one of {sorted(STOP_AFTER_STAGES)}")
    reading = clean(raw.get("reading_preference") or "auto").lower()
    if reading not in READING_PREFERENCES:
        raise ValueError(f"workflow.reading_preference must be one of {sorted(READING_PREFERENCES)}")
    if reading == "codex_fast" and raw.get("user_disabled_claude") is not True and raw.get("claude_unavailable") is not True:
        raise ValueError("codex_fast requires user_disabled_claude=true or claude_unavailable=true")
    if reading == "codex_fast" and raw.get("user_disabled_claude") is True:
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
    if mode != "comprehensive" and (not rationale or not question):
        raise ValueError("non-comprehensive workflow requires research_question and workflow.rationale")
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
    for index, decision in enumerate(decisions):
        if not isinstance(decision, dict) or clean(decision.get("decision")).lower() not in {"include", "exclude"} or not clean(decision.get("channel")) or not clean(decision.get("reason")):
            raise ValueError(f"channel_decisions[{index}] requires channel, include/exclude decision, and reason")
    considered = {clean(item.get("channel")).lower() for item in decisions}
    if workflow["mode"] == "comprehensive":
        for baseline in ("neurips/nips", "iclr", "icml", "arxiv"):
            aliases = {baseline}
            if baseline == "neurips/nips":
                aliases.update({"neurips", "nips"})
            if not considered & aliases:
                raise ValueError(f"Baseline channel not considered: {baseline}")
    for index, source in enumerate(plan["sources"]):
        if not isinstance(source, dict) or clean(source.get("type")).lower() not in SUPPORTED_SOURCE_TYPES:
            raise ValueError(f"sources[{index}] has unsupported type")
        kind = clean(source.get("type")).lower()
        if kind in {"arxiv", "biorxiv"} and (not date_text(source.get("start_date")) or not date_text(source.get("end_date"))):
            raise ValueError(f"sources[{index}] {kind} requires concrete start_date and end_date")
        if kind in {"arxiv", "biorxiv"} and any(key in source for key in ("limit", "max_results", "sample_limit")):
            raise ValueError(f"sources[{index}] {kind} cannot use a result limit; every selected date shard must be complete")
        if kind == "venue":
            if len(source.get("years") or []) != 1:
                raise ValueError(f"sources[{index}] venue requires exactly one resolved year")
            if source.get("complete_catalog") is not True:
                raise ValueError(f"sources[{index}] venue must set complete_catalog=true")
            if source.get("require_complete_abstracts") is False:
                raise ValueError(
                    f"sources[{index}] venue cannot disable abstracts; every formal conference record must have a real abstract"
                )
            source["require_complete_abstracts"] = True
            if any(key in source for key in ("limit", "max_results", "sample_limit")):
                raise ValueError(f"sources[{index}] venue cannot use a result limit; conference metadata must be complete")
            if any(source.get(key) for key in ("queries", "categories", "tracks")):
                raise ValueError(f"sources[{index}] venue cannot apply topic/category/track filters during acquisition")
            if "minimum_catalog_records" in source:
                raise ValueError(
                    f"sources[{index}].minimum_catalog_records is unsupported; "
                    "catalog completeness must come from the owning channel's structured exhaustion evidence"
                )
    if workflow["mode"] == "comprehensive" and not request_scope["user_specified_time"] and not request_scope["user_specified_channels"]:
        as_of = date_text(request_scope.get("as_of_date"))
        if not as_of:
            raise ValueError("Default research scope requires request_scope.as_of_date")
        as_of_date = date.fromisoformat(as_of)
        month = as_of_date.month - 6
        year = as_of_date.year
        if month <= 0:
            month += 12
            year -= 1
        trailing_start = date(year, month, min(as_of_date.day, calendar.monthrange(year, month)[1])).isoformat()
        baseline_venues = {"neurips", "nips", "iclr", "icml"}
        venue_ids = {clean(source.get("venue_id")).lower() for source in plan["sources"] if clean(source.get("type")).lower() == "venue"}
        if not ({"neurips", "nips"} & venue_ids) or not {"iclr", "icml"}.issubset(venue_ids):
            raise ValueError("Default research scope requires NeurIPS/NIPS, ICLR, and ICML sources")
        arxiv_sources = [source for source in plan["sources"] if clean(source.get("type")).lower() == "arxiv"]
        if len(arxiv_sources) != 1 or date_text(arxiv_sources[0].get("start_date")) != trailing_start or date_text(arxiv_sources[0].get("end_date")) != as_of:
            raise ValueError("Default research scope requires exactly one arXiv source covering the trailing six calendar months")
        for source in plan["sources"]:
            kind = clean(source.get("type")).lower()
            if kind == "venue" and source.get("latest_usable_year") is not True:
                raise ValueError("Every default-scope conference must be resolved to its latest usable metadata year")
        adaptive = [source for source in plan["sources"] if not (clean(source.get("type")).lower() == "venue" and clean(source.get("venue_id")).lower() in baseline_venues) and clean(source.get("type")).lower() != "arxiv"]
        if not 1 <= len(adaptive) <= 3:
            raise ValueError("Default research scope requires one to three topic-adaptive channels")
        for source in adaptive:
            kind = clean(source.get("type")).lower()
            if kind != "venue" and (date_text(source.get("start_date")) != trailing_start or date_text(source.get("end_date")) != as_of):
                raise ValueError("Adaptive non-conference channels must use the same trailing six-month window as arXiv")
    return plan


def _cache_fresh(payload: dict[str, Any], max_age_days: float) -> bool:
    try:
        stamp = datetime.fromisoformat(str(payload.get("fetched_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - stamp).total_seconds() <= max(0.0, max_age_days) * 86400


def _source_cache_path(spec: dict[str, Any], cache_key: str) -> Path:
    kind = re.sub(r"[^a-z0-9._-]+", "_", clean(spec.get("type")).lower()) or "unknown"
    if kind == "venue":
        return channel_for_spec(spec).metadata_cache_path(spec)
    start = date_text(spec.get("start_date")) or "undated"
    end = date_text(spec.get("end_date")) or "undated"
    return METADATA_CACHE_ROOT / kind / f"{start}_{end}_{cache_key[:12]}.json"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _move_preserving(path: Path, destination: Path) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_hash = _file_sha256(path)
    final = destination
    if final.exists():
        if os.path.samefile(path, final):
            return {"source": str(path), "destination": str(final), "sha256": source_hash, "action": "already_canonical"}
        if _file_sha256(final) == source_hash:
            path.unlink()
            return {"source": str(path), "destination": str(final), "sha256": source_hash, "action": "deduplicated"}
        final = destination.with_name(f"{destination.stem}.{source_hash[:12]}{destination.suffix}")
    shutil.move(str(path), str(final))
    return {"source": str(path), "destination": str(final), "sha256": source_hash, "action": "moved"}


def _upgrade_selected_legacy_conference_cache(
    channel: Any,
    payload: Any,
    spec: dict[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    try:
        legacy_schema = int(payload.get("schema_version") or 0)
    except (TypeError, ValueError):
        return None
    if legacy_schema not in channel.legacy_metadata_schemas:
        return None
    rows = payload.get("papers")
    if not isinstance(rows, list) or not rows:
        return None
    normalized = [normalize(row, "venue") for row in rows if isinstance(row, dict)]
    if len(normalized) != len(rows):
        return None
    years = [int(value) for value in spec.get("years") or []]
    if len(years) != 1:
        return None
    original_digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    source_receipt = dict(payload.get("receipt") or {})
    source_receipt.pop("minimum_catalog_records", None)
    source_receipt.update({
        "channel": channel.id,
        "requested_years": years,
        "effective_years": years,
        "year_fallback": False,
        "year_fallback_reason": "",
        "required_metadata_audit": required_metadata_audit(
            normalized,
            channel.required_metadata_fields,
        ),
        "cache_upgrade": {
            "from_schema_version": legacy_schema,
            "source_sha256": original_digest,
            "validated_at": now_iso(),
        },
    })
    upgraded = {
        **payload,
        "schema_version": channel.metadata_schema,
        "channel": channel.id,
        "cache_key": stable_hash(spec),
        "source": spec,
        "papers": normalized,
        "receipt": source_receipt,
        "upgraded_from_schema_version": legacy_schema,
        "upgraded_at": now_iso(),
    }
    complete, audit = channel.validate_cache(upgraded, spec)
    if not complete:
        return None
    source_receipt["metadata_audit"] = audit
    return upgraded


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
        legacy_path = METADATA_CACHE_ROOT / f"{candidate_key}.json"
        if policy != "refresh" and not candidate_path.exists() and legacy_path.is_file():
            _move_preserving(legacy_path, candidate_path)
        if policy in {"reuse", "only"}:
            candidate_payload = read_json(candidate_path, {})
            upgraded = _upgrade_selected_legacy_conference_cache(
                channel,
                candidate_payload,
                candidate_spec,
            )
            if upgraded is not None:
                write_json(candidate_path, upgraded)
                candidate_payload = upgraded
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
        return channel.metadata_fetcher(runtime_spec)

    papers, source_receipt = channel.fetch_metadata(spec, fetch_exact=fetch_exact)
    if kind == "venue" and source_receipt.get("complete_catalog") is not True:
        raise RuntimeError("Venue adapter did not prove complete-catalog acquisition")
    effective_years = [int(value) for value in source_receipt.get("effective_years") or []]
    if len(effective_years) != 1:
        raise RuntimeError("Venue adapter did not bind exactly one effective year")
    effective_spec = {**spec, "years": effective_years}
    cache_path = channel.metadata_cache_path(effective_spec)
    if selected_cache:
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
        raise RuntimeError(
            "Conference metadata cannot be cached until its source, year, "
            f"catalog size, identities, and abstracts are proven: {audit}"
        )
    source_receipt["metadata_audit"] = audit
    write_json(cache_path, payload)
    return normalized, {"status": "cache_miss", "cache_path": str(cache_path), "fetched_at": payload["fetched_at"], "count": len(normalized), "details": source_receipt}


def deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_identity: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["identity"]
        current = by_identity.get(key)
        if current is None:
            by_identity[key] = row
            continue
        current_is_venue = clean(current.get("source_type")).lower() == "venue"
        row_is_venue = clean(row.get("source_type")).lower() == "venue"
        preferred = row if row_is_venue and not current_is_venue else current
        if row_is_venue == current_is_venue and len(clean(row.get("abstract"))) > len(clean(current.get("abstract"))):
            preferred = row
        alternate = current if preferred is row else row
        if len(clean(alternate.get("abstract"))) > len(clean(preferred.get("abstract"))):
            preferred = {**preferred, "abstract": alternate.get("abstract", "")}
        by_identity[key] = preferred
    return list(by_identity.values())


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
