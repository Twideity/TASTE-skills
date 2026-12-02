from __future__ import annotations

import hashlib
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .defaults import CACHE_POLICY, DEFAULT_FINAL_TARGET, DEFAULT_SHORTLIST_TARGET, METADATA_CACHE_MAX_AGE_DAYS, DEFAULT_READING_PREFERENCE, NATIVE_READING_PREFERENCES
from .fulltext import acquire_many
from .metadata import clean, deduplicate, fetch_source, paper_identity, validate_plan
from .channels.runtime import (
    AuthoritativeEmptyCatalog,
    IncompleteCatalogError,
    abstract_is_available_or_verified,
    abstract_unavailable_verified,
)
from .reading_artifacts import (
    READ_CONTRACT_VERSION, _aggregate, _fingerprints, _fulltext_items,
    _research_context, _source_evidence, _normalized_title, fulltext_coverage, validate_reads,
)
from .storage import now_iso, read_json, require_run, run_lock, stable_hash, update_run, write_json, write_text


METADATA_COMPONENTS = ("topic_fit", "transferability_potential", "abstract_specificity")
METADATA_MAXIMA = {"topic_fit": 50, "transferability_potential": 30, "abstract_specificity": 20}
FULLTEXT_COMPONENTS = ("match_score", "transferability_score")
FULLTEXT_MAXIMA = {"match_score": 10, "transferability_score": 10}
STAGE_ORDER = {"metadata": 0, "shortlist": 1, "fulltext": 2, "reading": 3, "recommendation": 4}


def _number(value: Any, *, label: str, minimum: float = 0, maximum: float = 100) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc
    if not math.isfinite(result) or result < minimum or result > maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return result


def _require_stage_allowed(directory: Path, stage: str) -> dict[str, Any]:
    plan = read_json(directory / "plan.json", {})
    workflow = plan.get("workflow") if isinstance(plan, dict) and isinstance(plan.get("workflow"), dict) else {}
    stop_after = clean(workflow.get("stop_after")).lower()
    if stop_after not in STAGE_ORDER:
        raise ValueError("plan.json lacks a valid workflow.stop_after")
    if STAGE_ORDER[stage] > STAGE_ORDER[stop_after]:
        raise ValueError(f"Plan stops after {stop_after}; {stage} would exceed the authorized workflow")
    return plan


def _require_plan_unchanged(directory: Path, plan: dict[str, Any] | None = None) -> dict[str, Any]:
    current = plan if isinstance(plan, dict) else read_json(directory / "plan.json", {})
    metadata = read_json(directory / "metadata.json", {})
    if not isinstance(current, dict) or metadata.get("plan_fingerprint") != stable_hash(current):
        raise ValueError("plan.json changed after metadata acquisition; create a child run or rerun metadata")
    return current


def _require_usable_metadata(metadata: dict[str, Any], plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Allow independent, identified records to progress without claiming full coverage."""
    if metadata.get("status") == "complete":
        return []
    gaps = [row for row in metadata.get("source_receipts") or []
            if row.get("status") not in {"complete", "authoritative_empty"}]
    if (metadata.get("status") == "complete_with_gaps"
            and (plan.get("workflow") or {}).get("allow_partial_sources") is True
            and metadata.get("papers")):
        return gaps or [{"status": "unresolved", "message": "Inspect metadata warnings"}]
    raise ValueError("metadata coverage is incomplete; repair sources or explicitly plan allow_partial_sources with disclosed gaps")


def _paper_lookup(
    papers: list[dict[str, Any]], identity_of=paper_identity
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for paper in papers:
        groups.setdefault(identity_of(paper), []).append(paper)
    conflicts = {key: [{"title": row.get("title"), "identifiers": row.get("identifiers"),
                       "url": row.get("url")} for row in rows]
                 for key, rows in groups.items() if len(rows) > 1}
    return {key: rows[0] for key, rows in groups.items() if len(rows) == 1}, conflicts


def reasoned_decisions(papers, selection_paths, *, identity_of=paper_identity):
    """Validate decisions against one inventory, including duplicates across batches."""
    by_identity, identity_conflicts = _paper_lookup(papers, identity_of)
    decisions: dict[str, dict[str, Any]] = {}
    for path in selection_paths:
        if path.suffix.lower() == ".jsonl":
            with path.expanduser().open(encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
        else:
            payload = read_json(path, None)
            rows = payload.get("selections") if isinstance(payload, dict) else payload
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"{path}: selection must contain a nonempty selections list")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"{path}: each selection must be an object")
            identity = clean(row.get("identity"))
            decision = clean(row.get("decision"))
            if identity in identity_conflicts:
                raise ValueError(f"{path}: selection identity is ambiguous; resolve conflicting source records: {identity}")
            if identity not in by_identity:
                raise ValueError(f"{path}: selection has unknown identity: {identity}")
            reason = row.get("reason")
            if decision not in {"read", "defer", "exclude"} or not isinstance(reason, str) or not clean(reason):
                raise ValueError(f"{path}: selection requires decision=read/defer/exclude and a specific reason")
            previous = decisions.get(identity)
            if "resolves" in row:
                if not previous or row["resolves"] != previous["decision"] or decision == "defer":
                    raise ValueError(f"{path}: resolving {identity} requires the recorded prior decision and a new read or exclude judgment")
                if decision == previous["decision"] and clean(reason) == clean(previous["reason"]):
                    raise ValueError(f"{path}: unchanged decision and reason for {identity}")
            elif previous:
                raise ValueError(f"{path}: duplicate identity {identity} (already {previous['decision']}, supplied {decision})")
            decisions[identity] = {**row, "identity": identity, "decision": decision}
    return decisions, by_identity, identity_conflicts


def select_papers(run_dir: Path, selection_path: Path) -> dict[str, Any]:
    """Question-driven screening, without inventing numerical relevance scores."""
    directory = require_run(run_dir)
    plan = _require_stage_allowed(directory, "shortlist")
    _require_plan_unchanged(directory, plan)
    metadata = read_json(directory / "metadata.json", {})
    gaps = _require_usable_metadata(metadata, plan)
    papers = metadata.get("papers") or []
    decisions, by_identity, identity_conflicts = reasoned_decisions(papers, [selection_path])
    selected = [{**by_identity[key], "selection_reason": clean(row["reason"])}
                for key, row in decisions.items() if row["decision"] == "read"]
    if not selected:
        raise ValueError("selection contains no papers to read")
    result = {
        "schema_version": 1, "run_id": directory.name,
        "selection_mode": "reasoned", "actual_count": len(selected),
        "papers": selected, "decisions": list(decisions.values()),
        "unreviewed_identities": sorted(set(by_identity) - set(decisions)),
        "unresolved_identity_conflicts": identity_conflicts,
        "source_gaps": gaps, "metadata_fingerprint": metadata.get("metadata_fingerprint"),
        "generated_at": now_iso(),
    }
    write_json(directory / "shortlist.json", result)
    update_run(directory, stage="shortlist_ready", counts={"metadata_papers": len(papers),
               "metadata_screened": len(decisions), "shortlist_actual": len(selected)},
               warnings=["Selected evidence has unresolved source coverage; see shortlist.source_gaps"] if gaps else [])
    return result


def run_metadata(plan_path: Path, run_dir: Path | None = None) -> dict[str, Any]:
    if run_dir is None:
        raise ValueError("metadata requires an explicit initialized run-dir")
    directory = require_run(run_dir)
    if plan_path.expanduser().resolve() != (directory / "plan.json").resolve():
        raise ValueError("metadata plan must be the plan.json inside the initialized run directory")
    with run_lock(directory, "metadata"):
        return _run_metadata_locked(plan_path, directory)


def _source_field_coverage(papers: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(papers)
    counts = {
        "title": sum(bool(clean(item.get("title"))) for item in papers),
        "authors": sum(bool(item.get("authors")) for item in papers),
        "abstract": sum(abstract_is_available_or_verified(item) for item in papers),
        "url": sum(bool(clean(item.get("url"))) for item in papers),
        "pdf_url": sum(bool(clean(item.get("pdf_url"))) for item in papers),
    }
    return {
        "record_count": total,
        **{f"{field}_count": count for field, count in counts.items()},
        **{f"{field}_coverage": round(count / total, 6) if total else 0.0 for field, count in counts.items()},
        "official_abstract_unavailable_count": sum(
            abstract_unavailable_verified(item) for item in papers
        ),
    }


def _metadata_coverage_notices(receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    notices: list[dict[str, Any]] = []
    for receipt in receipts:
        source = receipt.get("source") if isinstance(receipt.get("source"), dict) else {}
        details = (receipt.get("cache") or {}).get("details") or {}
        if details.get("coverage_scope") in {"snapshot", "query_snapshot"}:
            notices.append({
                "severity": "notice", "kind": "point_in_time_coverage",
                "source_index": receipt.get("index"),
                "snapshot_as_of": details.get("snapshot_as_of"),
                "scope": details.get("coverage_scope"),
                "provisional_days": details.get("provisional_days", []),
            })
        effective_source = (
            receipt.get("effective_source")
            if isinstance(receipt.get("effective_source"), dict)
            else source
        )
        coverage = receipt.get("field_coverage") if isinstance(receipt.get("field_coverage"), dict) else {}
        total = int(coverage.get("record_count") or 0)
        if total <= 0:
            continue
        for field in ("authors", "abstract", "pdf_url"):
            present = int(coverage.get(f"{field}_count") or 0)
            if present >= total:
                continue
            notices.append({
                "severity": "notice",
                "kind": f"{field}_incomplete",
                "source_index": receipt.get("index"),
                "venue": clean(source.get("venue_id") or source.get("venue")),
                "year": int((effective_source.get("years") or [0])[0] or 0),
                "field": field,
                "record_count": total,
                "present_count": present,
                "missing_count": total - present,
                "coverage": coverage.get(f"{field}_coverage"),
            })
    return notices


def _run_metadata_locked(plan_path: Path, directory: Path) -> dict[str, Any]:
    plan = validate_plan(read_json(plan_path, {}))
    continuation = read_json(directory / "continuation.json", {})
    inherited = continuation.get("inherited_workflow_settings") if isinstance(continuation, dict) else {}
    if isinstance(inherited, dict) and inherited:
        workflow = plan.get("workflow") or {}
        mismatched = [key for key, value in inherited.items() if workflow.get(key) != value]
        if mismatched:
            raise ValueError(
                "Child plan violates the inherited conversation-level reading preference: " + ", ".join(mismatched)
            )
    write_json(directory / "plan.json", plan)
    policy = clean(plan.get("cache_policy") or CACHE_POLICY).lower()
    if policy not in {"reuse", "refresh", "only"}:
        raise ValueError("cache_policy must be reuse, refresh, or only")
    max_age_days = _number(plan.get("metadata_cache_max_age_days", METADATA_CACHE_MAX_AGE_DAYS), label="metadata_cache_max_age_days", maximum=3650)
    all_rows: list[dict[str, Any]] = []
    receipts_by_index: dict[int, dict[str, Any]] = {}
    papers_by_index: dict[int, list[dict[str, Any]]] = {}
    warnings: list[str] = []
    sources = plan["sources"]
    update_run(directory, stage="metadata_crawl", counts={"sources": len(sources), "completed_sources": 0, "raw_papers": 0})
    receipt_dir = directory / "source_receipts"

    def fetch_one(index: int, spec: dict[str, Any]) -> tuple[int, list[dict[str, Any]], dict[str, Any], str]:
        try:
            papers, source_receipt = fetch_source(spec, policy=policy, max_age_days=max_age_days)
            details = source_receipt.get("details") if isinstance(source_receipt, dict) else None
            coverage_status = details.get("status") if isinstance(details, dict) else "complete"
            effective_source = dict(spec)
            if (
                clean(spec.get("type")).lower() == "venue"
                and isinstance(details, dict)
                and len(details.get("effective_years") or []) == 1
            ):
                effective_source["years"] = [int(details["effective_years"][0])]
            row = {
                "index": index,
                "source": spec,
                "effective_source": effective_source,
                "status": coverage_status,
                "paper_count": len(papers),
                "field_coverage": _source_field_coverage(papers),
                "cache": source_receipt,
            }
            warning = f"Source {index} coverage is {coverage_status}; inspect receipt and repair before scoring" if coverage_status != "complete" else ""
        except Exception as exc:
            papers = []
            root = exc
            while root.__cause__ is not None:
                root = root.__cause__
            source_status = (
                "authoritative_empty"
                if isinstance(root, AuthoritativeEmptyCatalog)
                else "incomplete"
                if isinstance(root, IncompleteCatalogError)
                else "error"
            )
            row = {
                "index": index,
                "source": spec,
                "status": source_status,
                "paper_count": 0,
                "error_type": type(exc).__name__,
                "message": str(exc)[:1000],
                "root_error_type": type(root).__name__,
                "root_message": str(root)[:1000],
                "authoritative_empty": source_status == "authoritative_empty",
            }
            if source_status == "authoritative_empty":
                warning = ""
            elif source_status == "incomplete":
                warning = f"Source {index} catalog is incomplete: {str(root)[:500]}"
            else:
                warning = f"Source {index} failed: {type(root).__name__}: {str(root)[:500]}"
        return index, papers, row, warning

    try:
        source_workers = max(1, min(8, int(os.environ.get("RECOMMEND_PAPERS_METADATA_SOURCE_WORKERS", "6") or 6), len(sources)))
    except (TypeError, ValueError):
        source_workers = min(6, len(sources))
    completed_sources = 0
    with ThreadPoolExecutor(max_workers=source_workers) as pool:
        futures = {pool.submit(fetch_one, index, spec): index for index, spec in enumerate(sources, 1)}
        for future in as_completed(futures):
            index, papers, row, warning = future.result()
            papers_by_index[index] = papers
            receipts_by_index[index] = row
            if warning:
                warnings.append(warning)
                warnings.sort()
            write_json(receipt_dir / f"{index:03d}.json", row)
            completed_sources += 1
            raw_count = sum(len(items) for items in papers_by_index.values())
            update_run(directory, stage="metadata_crawl", counts={"sources": len(sources), "completed_sources": completed_sources, "raw_papers": raw_count, "metadata_source_workers": source_workers}, warnings=warnings)
    receipts = [receipts_by_index[index] for index in range(1, len(sources) + 1)]
    # Query provenance is run-local; never attach it to shared source caches.
    all_rows = [{**paper, "discovery_source_indices": [index]}
                for index in range(1, len(sources) + 1) for paper in papers_by_index.get(index, [])]
    papers = deduplicate(all_rows)
    coverage_notices = _metadata_coverage_notices(receipts)
    all_sources_resolved = all(
        clean(row.get("status")).lower() in {"complete", "authoritative_empty"}
        for row in receipts
    )
    status = (
        "complete"
        if all_sources_resolved and not warnings
        else "complete_with_gaps"
        if papers
        else "blocked"
    )
    payload = {
        "schema_version": 1,
        "run_id": directory.name,
        "run_dir": str(directory),
        "status": status,
        "generated_at": now_iso(),
        "raw_count": len(all_rows),
        "deduplicated_count": len(papers),
        "plan_fingerprint": stable_hash(plan),
        "metadata_fingerprint": stable_hash({"plan": plan, "papers": papers}),
        "metadata_profile": "full_metadata",
        "coverage_notices": coverage_notices,
        "papers": papers,
        "source_receipts": receipts,
        "warnings": warnings,
    }
    write_json(directory / "metadata.json", payload)
    stage = "metadata_ready" if status == "complete" else "metadata_incomplete" if papers else "metadata_blocked"
    update_run(
        directory,
        stage=stage,
        status="active" if status == "complete" or papers else "blocked",
        counts={"sources": len(sources), "completed_sources": len(sources), "raw_papers": len(all_rows), "metadata_papers": len(papers)},
        warnings=warnings,
        coverage_notices=coverage_notices,
    )
    return payload


def _score_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("scores", "papers", "items"):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
    raise ValueError("Score artifact must be a list or contain scores/papers/items")


def build_shortlist(run_dir: Path, scores_path: Path, target: int | None) -> dict[str, Any]:
    directory = require_run(run_dir)
    plan = _require_stage_allowed(directory, "shortlist")
    _require_plan_unchanged(directory, plan)
    metadata = read_json(directory / "metadata.json", {})
    papers = metadata.get("papers") if isinstance(metadata, dict) else None
    if not isinstance(papers, list) or not papers:
        raise ValueError("metadata.json is missing or empty")
    source_gaps = _require_usable_metadata(metadata, plan)
    by_identity, conflicts = _paper_lookup([item for item in papers if isinstance(item, dict)])
    if conflicts:
        raise ValueError("metadata contains ambiguous identities; resolve conflicts before numeric ranking")
    rows = _score_rows(read_json(scores_path, None))
    scored: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        identity = clean(row.get("identity"))
        if identity not in by_identity:
            raise ValueError(f"scores[{index}] identity is not in metadata: {identity}")
        if identity in scored:
            raise ValueError(f"Duplicate metadata score identity: {identity}")
        components = row.get("components") if isinstance(row.get("components"), dict) else {}
        values = {name: _number(components.get(name), label=f"scores[{index}].components.{name}", maximum=METADATA_MAXIMA[name]) for name in METADATA_COMPONENTS}
        total = round(sum(values.values()), 4)
        declared = _number(row.get("metadata_score"), label=f"scores[{index}].metadata_score")
        if abs(total - declared) > 0.01:
            raise ValueError(f"scores[{index}] metadata_score does not equal component sum")
        reason = clean(row.get("reason"))
        uncertainty = clean(row.get("uncertainty"))
        if not reason or not uncertainty:
            raise ValueError(f"scores[{index}] requires reason and uncertainty")
        scored[identity] = {"identity": identity, "metadata_score": total, "components": values, "reason": reason, "uncertainty": uncertainty}
    missing = sorted(set(by_identity) - set(scored))
    if missing:
        raise ValueError(f"Codex must score every metadata paper before shortlisting; missing={len(missing)}")
    ordered = sorted(scored.values(), key=lambda item: (-item["metadata_score"], item["identity"]))
    planned_target = (plan.get("workflow") or {}).get("shortlist_target")
    if target is not None and planned_target is not None and int(target) != int(planned_target):
        raise ValueError("--target conflicts with workflow.shortlist_target")
    target_count = int(target if target is not None else planned_target or DEFAULT_SHORTLIST_TARGET)
    if target_count < 1:
        raise ValueError("shortlist target must be a positive integer")
    selected = ordered[:target_count]
    shortlist_papers = [{**by_identity[item["identity"]], "metadata_evaluation": item} for item in selected]
    scores_payload = {"schema_version": 1, "run_id": directory.name, "scored_count": len(ordered), "scores": ordered, "generated_at": now_iso()}
    write_json(directory / "metadata_scores.json", scores_payload)
    payload = {
        "schema_version": 1,
        "run_id": directory.name,
        "target_count": target_count,
        "actual_count": len(shortlist_papers),
        "shortfall": max(0, target_count - len(shortlist_papers)),
        "papers": shortlist_papers,
        "source_gaps": source_gaps,
        "metadata_fingerprint": metadata.get("metadata_fingerprint"),
        "generated_at": now_iso(),
    }
    write_json(directory / "shortlist.json", payload)
    update_run(directory, stage="shortlist_ready", counts={"metadata_papers": len(papers), "metadata_scored": len(ordered), "shortlist_target": target_count, "shortlist_actual": len(shortlist_papers)})
    return payload


def _fulltext_round_incident(
    result: dict[str, Any],
    shortlist: dict[str, Any],
    archive_path: Path,
    invocation_index: int,
) -> dict[str, Any]:
    attempted_identity_count = len(shortlist.get("papers") or [])
    failure_steps: dict[str, int] = {}
    unavailable_by_venue: dict[str, int] = {}
    for item in result.get("items") or []:
        paper = item.get("paper") if isinstance(item, dict) and isinstance(item.get("paper"), dict) else {}
        venue = clean(paper.get("venue")) or "unknown"
        if item.get("full_text_available") is not True:
            unavailable_by_venue[venue] = unavailable_by_venue.get(venue, 0) + 1
            item_reason = clean(item.get("error_type") or item.get("status") or item.get("message"))
            if item_reason:
                key = f"item:{item_reason}"
                failure_steps[key] = failure_steps.get(key, 0) + 1
        attempt_payload = item.get("attempts")
        attempt_groups = (
            attempt_payload.values()
            if isinstance(attempt_payload, dict)
            else [attempt_payload]
            if isinstance(attempt_payload, list)
            else []
        )
        for attempts in attempt_groups:
            for attempt in attempts or []:
                if not isinstance(attempt, dict):
                    continue
                try:
                    status_code = int(attempt.get("status_code") or 0)
                except (TypeError, ValueError):
                    status_code = 0
                failed = (
                    attempt.get("accepted") is False
                    or status_code >= 400
                    or clean(attempt.get("status")).lower() in {"error", "skipped_cooldown", "skipped_persisted_cooldown"}
                    or bool(attempt.get("error_type"))
                )
                if not failed:
                    continue
                kind = clean(attempt.get("kind")) or "unknown"
                reason = clean(
                    attempt.get("reason")
                    or attempt.get("status")
                    or attempt.get("error_type")
                    or attempt.get("status_code")
                    or "rejected"
                )
                key = f"{kind}:{reason}"
                failure_steps[key] = failure_steps.get(key, 0) + 1
    shortlist_fingerprint = clean(result.get("shortlist_fingerprint"))
    return {
        "incident_id": f"fulltext:{invocation_index:04d}:{shortlist_fingerprint}",
        "kind": "fulltext_round",
        "at": result.get("completed_at") or now_iso(),
        "invocation_index": invocation_index,
        "attempted_identity_count": attempted_identity_count,
        "status": result.get("status"),
        "requested_count": int(result.get("requested_count") or 0),
        "ready_count": int(result.get("full_text_ready_count") or 0),
        "unavailable_count": int(result.get("requested_count") or 0) - int(result.get("full_text_ready_count") or 0),
        "unavailable_by_venue": dict(sorted(unavailable_by_venue.items())),
        "failure_step_counts": dict(sorted(failure_steps.items())),
        "cooldown_requeue": result.get("cooldown_requeue") or {},
        "shortlist_fingerprint": shortlist_fingerprint,
        "archive_path": str(archive_path),
    }


def _archive_fulltext_round(
    directory: Path,
    result: dict[str, Any],
    shortlist: dict[str, Any],
) -> tuple[Path, int, dict[str, Any]]:
    history_dir = directory / "fulltext_rounds"
    with run_lock(directory, "fulltext-history"):
        indices = []
        for path in history_dir.glob("*.json"):
            try:
                indices.append(int(path.stem))
            except ValueError:
                continue
        invocation_index = max(indices, default=-1) + 1
        archive_path = history_dir / f"{invocation_index:04d}.json"
        archived = {
            **result,
            "history_schema_version": 1,
            "history_invocation_index": invocation_index,
            "attempted_identity_count": len(shortlist.get("papers") or []),
        }
        write_json(archive_path, archived)
    return archive_path, invocation_index, _fulltext_round_incident(result, shortlist, archive_path, invocation_index)


def run_fulltext(run_dir: Path, workers: int, candidates_path: Path | None = None) -> dict[str, Any]:
    directory = require_run(run_dir)
    with run_lock(directory, "fulltext"):
        return _run_fulltext_locked(directory, workers, candidates_path)


def _run_fulltext_locked(directory: Path, workers: int, candidates_path: Path | None = None) -> dict[str, Any]:
    plan = _require_stage_allowed(directory, "fulltext")
    _require_plan_unchanged(directory, plan)
    shortlist = read_json(directory / "shortlist.json", {})
    papers = shortlist.get("papers") if isinstance(shortlist, dict) else None
    if not isinstance(papers, list) or not papers:
        raise ValueError("shortlist.json is missing or empty")
    metadata = read_json(directory / "metadata.json", {})
    source_gaps = _require_usable_metadata(metadata, plan)
    if shortlist.get("metadata_fingerprint") != metadata.get("metadata_fingerprint"):
        raise ValueError("shortlist.json is stale because metadata changed; rerun scoring and shortlist")
    if candidates_path is not None:
        candidates = read_json(candidates_path, None)
        known = {paper_identity(paper) for paper in papers}
        if not isinstance(candidates, dict) or set(candidates) - known:
            raise ValueError("public candidates must map only shortlisted paper identities to candidate lists")
        for identity, entries in candidates.items():
            if not isinstance(entries, list) or len(entries) > 5 or any(not isinstance(entry, dict) for entry in entries):
                raise ValueError(f"public candidates for {identity} must be a list of at most five objects")
        papers = [{**paper, "metadata": {**(paper.get("metadata") or {}),
                   "public_fulltext_candidates": candidates.get(paper_identity(paper), [])}}
                  for paper in papers]
    result = acquire_many(papers, directory, workers)
    result["source_gaps"] = source_gaps
    result["metadata_fingerprint"] = metadata.get("metadata_fingerprint")
    result["shortlist_fingerprint"] = stable_hash(shortlist)
    archive_path, invocation_index, incident = _archive_fulltext_round(directory, result, shortlist)
    result["history_entry_path"] = str(archive_path)
    result["history_invocation_index"] = invocation_index
    write_json(directory / "full_text_results.json", result)
    requested = int(result.get("requested_count") or 0)
    ready = int(result.get("full_text_ready_count") or 0)
    update_run(
        directory,
        stage="fulltext_complete",
        status="active",
        counts={
            "requested": requested,
            "completed": requested,
            "ready": ready,
            "full_text_ready": ready,
            "fulltext_history_entries": invocation_index + 1,
        },
        warnings=([f"Full text not obtained for {requested - ready} papers"] if ready != requested else [])
                 + (["Some discovery sources remain incomplete; do not claim exhaustive coverage"] if source_gaps else []),
        incidents=[incident],
    )
    return result


def _jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSONL at line {line_number}") from exc
        if not isinstance(item, dict):
            raise ValueError(f"Evidence card line {line_number} must be an object")
        rows.append(item)
    return rows


def _fast_card_valid(card: dict[str, Any], expected: dict[str, Any], batch_id: int) -> bool:
    if clean(card.get("identity")) != clean(expected.get("identity")) or int(card.get("batch_id") or 0) != batch_id:
        return False
    if expected.get("reading_input_id") and card.get("reading_input_id") != expected["reading_input_id"]:
        return False
    if not _normalized_title(card.get("title")) or _normalized_title(card.get("title")) != _normalized_title(expected.get("title")):
        return False
    cited = Path(clean(card.get("full_text_path"))).expanduser()
    wanted = Path(clean(expected.get("full_text_path"))).expanduser()
    if not cited.is_file() or cited.resolve() != wanted.resolve():
        return False
    if expected.get("full_text_sha256") and hashlib.sha256(cited.read_bytes()).hexdigest() != expected["full_text_sha256"]:
        return False
    if clean(expected.get("local_pdf_path")):
        pdf = Path(clean(expected["local_pdf_path"])).expanduser()
        if not pdf.is_file() or hashlib.sha256(pdf.read_bytes()).hexdigest() != expected.get("pdf_sha256"):
            return False
    # Reading alone does not require a numerical recommendation score.
    if any(key in card for key in ("match_score", "transferability_score", "final_score")):
        try:
            match = _number(card.get("match_score"), label="match_score", maximum=10)
            transfer = _number(card.get("transferability_score"), label="transferability_score", maximum=10)
            total = _number(card.get("final_score"), label="final_score", maximum=20)
        except ValueError:
            return False
        if abs(round(match + transfer, 4) - total) > 0.01:
            return False
    return all(card.get(key) for key in ("title", "summary", "decisive_evidence", "limitations", "borrowable_elements", "confidence"))


def _fast_reading_authorized(directory: Path, plan: dict[str, Any]) -> bool:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    planned = clean(workflow.get("reading_preference") or DEFAULT_READING_PREFERENCE).lower() in NATIVE_READING_PREFERENCES
    observed = read_json(directory / "claude_read_results.json", {}).get("status") == "claude_unavailable"
    return planned or observed


def _current_reads(directory: Path) -> dict[str, Any]:
    recorded = read_json(directory / "read_artifacts.json", {})
    if (read_json(directory / "reading_mode.json", {}).get("mode") != "external_claude_per_paper"
            or recorded.get("status") != "complete" or recorded.get("read_contract_version") != READ_CONTRACT_VERSION
            or recorded.get("fulltext_results_fingerprint") != stable_hash(read_json(directory / "full_text_results.json", {}))):
        raise ValueError("External reader mode requires current validated single-paper reads")
    current = validate_reads(directory, persist=False)
    if current.get("status") != "complete":
        raise ValueError("Single-paper reads changed or are incomplete; rerun validate-reads")
    recorded_ids = [clean(item.get("identity")) for item in recorded.get("items") or [] if isinstance(item, dict)]
    if len(recorded_ids) != len(set(recorded_ids)) or set(recorded_ids) != {item["identity"] for item in current["items"]}:
        raise ValueError("Validated reading identities do not match the current acquired papers")
    aggregate = directory / "read.md"
    if not aggregate.is_file() or aggregate.read_text(encoding="utf-8") != _aggregate(current["items"]):
        raise ValueError("Aggregated read.md changed or is stale; rerun validate-reads")
    return current


def _current_fast_items(directory: Path, plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, tuple[int, dict[str, Any]]]]:
    payload = read_json(directory / "codex_fast_batches.json", {})
    modes = {"codex_fast_three_batches", "codex_fast_batches"}
    if (read_json(directory / "reading_mode.json", {}).get("mode") not in modes
            or payload.get("status") != "ready" or payload.get("reading_mode") not in modes
            or payload.get("authorization") not in {"native_selected", "user_disabled_claude", "plan_claude_unavailable", "observed_claude_unavailable"}
            or not _fast_reading_authorized(directory, plan)
            or payload.get("fulltext_results_fingerprint") != stable_hash(read_json(directory / "full_text_results.json", {}))):
        raise ValueError("Codex reading batches are stale, incomplete, or unauthorized")
    acquired = {clean(item.get("identity")): item for item in _fulltext_items(directory)}
    context = _research_context(directory)
    expected = {}
    if payload.get("research_context", {}) != context:
        raise ValueError("Codex reading batches belong to a different research context")
    for batch in payload.get("batches") or []:
        for item in batch.get("items") or []:
            identity = clean(item.get("identity"))
            if identity in expected or identity not in acquired:
                raise ValueError("Codex reading batches contain duplicate or unexpected paper identities")
            source = acquired[identity]
            fingerprints = _fingerprints(source)
            if (item.get("research_context", {}) != context
                    or item.get("source_evidence") != _source_evidence(source.get("paper") or {})
                    or clean(item.get("full_text_path")) != clean(source.get("text_path"))
                    or clean(item.get("local_pdf_path")) != clean(source.get("pdf_path"))
                    or item.get("full_text_sha256") != fingerprints["full_text_sha256"]
                    or item.get("pdf_sha256", "") != fingerprints["pdf_sha256"]):
                raise ValueError("Codex reading input or context changed; prepare fresh batches")
            expected[identity] = (int(batch.get("batch_id") or 0), item)
    if set(expected) != set(acquired):
        raise ValueError("Codex reading batches do not cover the current acquired papers")
    return payload, expected


def finalize(run_dir: Path, evidence_path: Path, target: int | None) -> dict[str, Any]:
    directory = require_run(run_dir)
    plan = read_json(directory / "plan.json", {})
    _require_plan_unchanged(directory, plan)
    if clean((plan.get("workflow") or {}).get("stop_after")).lower() != "recommendation":
        raise ValueError("This run was not planned for recommendation; do not execute final ranking on an intermediate workflow")
    metadata = read_json(directory / "metadata.json", {})
    shortlist = read_json(directory / "shortlist.json", {})
    reading_mode = read_json(directory / "reading_mode.json", {}).get("mode")
    native_modes = {"codex_fast_three_batches", "codex_fast_batches"}
    fast_mode = reading_mode in native_modes
    if fast_mode:
        fast_batches, fast_items = _current_fast_items(directory, plan)
        reads = {}
    else:
        read_artifacts = _current_reads(directory)
        reads = {item["identity"]: item for item in read_artifacts["items"]}
    fulltext = read_json(directory / "full_text_results.json", {})
    fulltext_fingerprint = stable_hash(fulltext)
    metadata_fingerprint = metadata.get("metadata_fingerprint")
    if metadata_fingerprint and (shortlist.get("metadata_fingerprint") != metadata_fingerprint or fulltext.get("metadata_fingerprint") != metadata_fingerprint or fulltext.get("shortlist_fingerprint") != stable_hash(shortlist)):
        raise ValueError("Downstream artifacts are stale because metadata or shortlist changed; rerun from shortlist/fulltext")
    items = fulltext.get("items") if isinstance(fulltext, dict) else None
    if not isinstance(items, list):
        raise ValueError("full_text_results.json is missing")
    ready = {clean(item.get("identity")): item for item in items if isinstance(item, dict) and item.get("full_text_available") is True}
    if not ready:
        raise ValueError("No successfully acquired full texts are available for reading or recommendation")
    cards = _jsonl(evidence_path)
    validated: dict[str, dict[str, Any]] = {}
    for index, card in enumerate(cards):
        identity = clean(card.get("identity"))
        if identity not in ready:
            raise ValueError(f"evidence card {index} is not a successfully acquired paper: {identity}")
        if not fast_mode and identity not in reads:
            raise ValueError(f"evidence card {index} has no validated single-paper read.md: {identity}")
        if identity in validated:
            raise ValueError(f"Duplicate evidence card: {identity}")
        cited_path = Path(clean(card.get("full_text_path"))).expanduser()
        expected_path = Path(clean(ready[identity].get("text_path"))).expanduser()
        if not cited_path.is_file() or cited_path.resolve() != expected_path.resolve():
            raise ValueError(f"evidence card {index} must cite the exact acquired full-text path")
        if fast_mode:
            batch_id, expected = fast_items[identity]
            if not _fast_card_valid(card, expected, batch_id):
                raise ValueError(f"evidence card {index} has invalid Codex reading evidence or changed input")
        else:
            read_path = Path(clean(card.get("read_path"))).expanduser()
            expected_read_path = Path(clean(reads[identity].get("read_path"))).expanduser()
            if not read_path.is_file() or read_path.resolve() != expected_read_path.resolve():
                raise ValueError(f"evidence card {index} must cite the exact validated single-paper read.md")
        values = {name: _number(card.get(name), label=f"evidence[{index}].{name}", maximum=FULLTEXT_MAXIMA[name]) for name in FULLTEXT_COMPONENTS}
        total = round(sum(values.values()), 4)
        declared = _number(card.get("final_score"), label=f"evidence[{index}].final_score", maximum=20)
        if abs(total - declared) > 0.01:
            raise ValueError(f"evidence card {index} final_score must equal match_score plus transferability_score")
        required_text = ("summary", "decisive_evidence", "limitations", "borrowable_elements", "confidence")
        if any(not card.get(key) for key in required_text):
            raise ValueError(f"evidence card {index} lacks required scientific analysis fields")
        disposition = clean(card.get("recommendation_status"))
        if disposition not in {"recommend", "watch", "exclude"} or not clean(card.get("quality_assessment")):
            raise ValueError(f"evidence card {index} requires recommendation_status (recommend/watch/exclude) and a grounded quality_assessment")
        if ((ready[identity].get("paper") or {}).get("metadata") or {}).get("is_retracted") is True and disposition != "exclude":
            raise ValueError(f"evidence card {index}: a known retracted paper must be excluded from positive recommendations")
        validated[identity] = {**card, **values, "final_score": total}
    missing = sorted(set(ready) - set(validated))
    if missing:
        raise ValueError(f"Codex must deep-read every acquired full text; missing evidence cards={len(missing)}")
    ordered = sorted(validated.values(), key=lambda item: (-item["final_score"], item["identity"]))
    if not ordered:
        raise ValueError("No validated evidence cards are available for final ranking")
    planned_target = (plan.get("workflow") or {}).get("final_target")
    if target is not None and planned_target is not None and int(target) != int(planned_target):
        raise ValueError("--target conflicts with workflow.final_target")
    target_count = int(target if target is not None else planned_target or DEFAULT_FINAL_TARGET)
    if target_count < 1:
        raise ValueError("final target must be a positive integer")
    eligible = [item for item in ordered if item["recommendation_status"] == "recommend"]
    payload = {
        "schema_version": 1,
        "run_id": directory.name,
        "target_count": target_count,
        "actual_count": min(target_count, len(eligible)),
        "shortfall": max(0, target_count - len(eligible)),
        "read_and_scored_count": len(ordered),
        "fulltext_coverage": fulltext_coverage(fulltext, shortlist),
        "read_contract_version": READ_CONTRACT_VERSION,
        "reading_mode": reading_mode if fast_mode else "external_claude_per_paper",
        "reading_fingerprint": stable_hash(fast_batches) if fast_mode else read_artifacts["reading_fingerprint"],
        "ranking": ordered,
        "recommendations": eligible[:target_count],
        "watchlist": [item for item in ordered if item["recommendation_status"] == "watch"],
        "excluded": [item for item in ordered if item["recommendation_status"] == "exclude"],
        "generated_at": now_iso(),
        "metadata_fingerprint": metadata.get("metadata_fingerprint"),
        "shortlist_fingerprint": stable_hash(shortlist),
        "fulltext_results_fingerprint": fulltext_fingerprint,
    }
    write_json(directory / "evidence_cards.validated.json", {"schema_version": 1, "cards": ordered})
    write_json(directory / "final_ranking.json", payload)
    update_run(directory, stage="final_ranking_ready", counts={"full_text_ready": len(ready), "deep_read_complete": len(ordered), "final_target": target_count, "final_actual": payload["actual_count"]})
    return payload


def complete(run_dir: Path, recommendations_path: Path) -> dict[str, Any]:
    directory = require_run(run_dir)
    plan = read_json(directory / "plan.json", {})
    _require_plan_unchanged(directory, plan)
    if clean((plan.get("workflow") or {}).get("stop_after")).lower() != "recommendation":
        raise ValueError("This run was not planned to finish at recommendation; create or update the proper active run plan")
    ranking = read_json(directory / "final_ranking.json", {})
    aggregate_reads = directory / "read.md"
    if ranking.get("reading_mode") not in {"codex_fast_three_batches", "codex_fast_batches"} and (not aggregate_reads.is_file() or len(aggregate_reads.read_text(encoding="utf-8").strip()) < 200):
        raise ValueError("Aggregated read.md is missing or incomplete")
    if ranking.get("read_contract_version") != READ_CONTRACT_VERSION:
        raise ValueError("final_ranking.json uses a stale reading contract; regenerate all per-paper reads and ranking")
    ranked = ranking.get("ranking") or []
    ranked_ids = [clean(card.get("identity")) for card in ranked if isinstance(card, dict)]
    if len(ranked_ids) != len(ranked) or len(ranked_ids) != len(set(ranked_ids)):
        raise ValueError("Final ranking contains invalid or duplicate paper identities")
    if ranking.get("reading_mode") in {"codex_fast_three_batches", "codex_fast_batches"}:
        fast_batches, expected = _current_fast_items(directory, plan)
        if (set(ranked_ids) != set(expected)
                or any(not _fast_card_valid(card, expected[identity][1], expected[identity][0]) for card, identity in zip(ranked, ranked_ids))):
            raise ValueError("Final ranking no longer has valid Codex reading evidence for every paper")
        reading_fingerprint = stable_hash(fast_batches)
    else:
        current = _current_reads(directory)
        expected = {item["identity"]: item for item in current["items"]}
        if set(ranked_ids) != set(expected) or any(
            Path(clean(card.get(key))).expanduser().resolve() != Path(expected[identity][key]).resolve()
            for card, identity in zip(ranked, ranked_ids) for key in ("read_path", "full_text_path")
        ):
            raise ValueError("Final ranking no longer cites the validated reading for every paper")
        reading_fingerprint = current["reading_fingerprint"]
    if ranking.get("reading_fingerprint") != reading_fingerprint:
        raise ValueError("Reading evidence changed after final ranking; rerun finalize")
    metadata = read_json(directory / "metadata.json", {})
    shortlist = read_json(directory / "shortlist.json", {})
    fulltext = read_json(directory / "full_text_results.json", {})
    metadata_fingerprint = metadata.get("metadata_fingerprint")
    if metadata_fingerprint and (
        ranking.get("metadata_fingerprint") != metadata_fingerprint
        or ranking.get("shortlist_fingerprint") != stable_hash(shortlist)
        or ranking.get("fulltext_results_fingerprint") != stable_hash(fulltext)
    ):
        raise ValueError("final_ranking.json is stale because upstream metadata changed; rerun downstream stages")
    recommendations = ranking.get("recommendations") if isinstance(ranking, dict) else None
    if not isinstance(recommendations, list) or not ranked or ranking.get("read_and_scored_count") != len(ranked):
        raise ValueError("final_ranking.json lacks completed evidence-based selection")
    ranked_by_id = dict(zip(ranked_ids, ranked))
    recommended_ids = [clean(item.get("identity")) for item in recommendations if isinstance(item, dict)]
    if (len(recommended_ids) != len(recommendations) or len(recommended_ids) != len(set(recommended_ids))
            or any(item != ranked_by_id.get(identity) or item.get("recommendation_status") != "recommend"
                   for item, identity in zip(recommendations, recommended_ids))):
        raise ValueError("Final recommendations do not match the validated ranked papers")
    text = recommendations_path.read_text(encoding="utf-8")
    if len(text.strip()) < 200:
        raise ValueError("recommendations.md is too short to contain useful recommendations")
    missing_titles = [clean(item.get("title") or (item.get("paper") or {}).get("title")) for item in recommendations if clean(item.get("title") or (item.get("paper") or {}).get("title")) not in text]
    if missing_titles:
        raise ValueError(f"recommendations.md does not mention {len(missing_titles)} final papers")
    target = directory / "recommendations.md"
    if recommendations_path.resolve() != target.resolve():
        write_text(target, text)
    state = update_run(directory, stage="complete", status="complete", counts={"final_actual": len(recommendations)})
    return {"status": "complete", "run_id": directory.name, "run_dir": str(directory), "recommendation_count": len(recommendations),
            "fulltext_coverage": fulltext_coverage(fulltext, shortlist), "run_state": state}


def finish_stage(run_dir: Path, stage: str, report_path: Path | None = None) -> dict[str, Any]:
    directory = require_run(run_dir)
    stage_name = clean(stage).lower()
    plan = read_json(directory / "plan.json", {})
    _require_plan_unchanged(directory, plan)
    planned_stop = clean((plan.get("workflow") or {}).get("stop_after")).lower()
    coverage = {}
    if planned_stop != stage_name:
        raise ValueError(f"Plan stop_after is {planned_stop or 'missing'}, not {stage_name}; do not mark an intermediate stage complete")
    if stage_name == "metadata":
        artifact = read_json(directory / "metadata.json", {})
        _require_usable_metadata(artifact, plan)
        count = len(artifact.get("papers") or [])
        valid = artifact.get("status") in {"complete", "complete_with_gaps"}
    elif stage_name == "shortlist":
        artifact = read_json(directory / "shortlist.json", {})
        metadata = read_json(directory / "metadata.json", {})
        count = len(artifact.get("papers") or [])
        _require_usable_metadata(metadata, plan)
        valid = count > 0 and artifact.get("metadata_fingerprint") == metadata.get("metadata_fingerprint")
    elif stage_name == "fulltext":
        artifact = read_json(directory / "full_text_results.json", {})
        metadata = read_json(directory / "metadata.json", {})
        shortlist = read_json(directory / "shortlist.json", {})
        coverage = {"fulltext_coverage": fulltext_coverage(artifact, shortlist)}
        count = sum(item.get("full_text_available") is True for item in artifact.get("items") or [] if isinstance(item, dict))
        valid = (
            artifact.get("status") in {"complete", "complete_with_gaps"}
            and count > 0
            and artifact.get("metadata_fingerprint") == metadata.get("metadata_fingerprint")
            and artifact.get("shortlist_fingerprint") == stable_hash(shortlist)
        )
    elif stage_name == "reading":
        artifact = read_json(directory / "read_artifacts.json", {})
        if read_json(directory / "reading_mode.json", {}).get("mode") in {"codex_fast_three_batches", "codex_fast_batches"}:
            fast_payload, expected_items = _current_fast_items(directory, plan)
            batches = fast_payload.get("batches") or []
            results = [read_json(Path(clean(batch.get("result_path"))), None) for batch in batches if isinstance(batch, dict)]
            count = sum(len(result) for result in results if isinstance(result, list))
            flat = [item for result in results if isinstance(result, list) for item in result if isinstance(item, dict)]
            actual_ids = [clean(item.get("identity")) for item in flat]
            fulltext = read_json(directory / "full_text_results.json", {})
            cards_valid = all(
                identity in expected_items and _fast_card_valid(card, expected_items[identity][1], expected_items[identity][0])
                for card in flat for identity in [clean(card.get("identity"))]
            )
            valid = (
                _fast_reading_authorized(directory, plan)
                and fast_payload.get("authorization") in {"native_selected", "user_disabled_claude", "plan_claude_unavailable", "observed_claude_unavailable"}
                and bool(expected_items)
                and count == len(expected_items)
                and len(actual_ids) == len(set(actual_ids))
                and len(results) == int(fast_payload.get("batch_count") or 3)
                and all(isinstance(result, list) for result in results)
                and set(actual_ids) == set(expected_items)
                and cards_valid
                and fast_payload.get("fulltext_results_fingerprint") == stable_hash(fulltext)
            )
        else:
            artifact = _current_reads(directory)
            count = int(artifact.get("validated_count") or 0)
            fulltext = read_json(directory / "full_text_results.json", {})
            valid = (
                read_json(directory / "reading_mode.json", {}).get("mode") == "external_claude_per_paper"
                and clean((plan.get("workflow") or {}).get("reading_preference")).lower() not in {"codex", "codex_fast"}
                and artifact.get("status") == "complete"
                and count > 0
                and artifact.get("fulltext_results_fingerprint") == stable_hash(fulltext)
            )
    else:
        raise ValueError("finish-stage supports metadata, shortlist, fulltext, or reading")
    if not valid:
        raise ValueError(f"Cannot finish at {stage_name}; its required artifact is missing or incomplete")
    if stage_name == "reading":
        coverage = {"fulltext_coverage": fulltext_coverage(fulltext, read_json(directory / "shortlist.json", {}))}
    if report_path is not None:
        report = report_path.read_text(encoding="utf-8").strip()
        if not report:
            raise ValueError("The synthesis report is empty")
        if report_path.resolve() != (directory / "recommendations.md").resolve():
            write_text(directory / "recommendations.md", report + "\n")
    state = update_run(directory, stage=f"{stage_name}_complete", status="complete", counts={f"{stage_name}_items": count})
    return {"status": "complete", "run_id": directory.name, "run_dir": str(directory), "completed_stage": stage_name, "item_count": count,
            **coverage,
            "validation_scope": "artifact consistency; not scientific correctness or field-wide coverage",
            "report_path": str(directory / "recommendations.md") if (directory / "recommendations.md").is_file() else None,
            "source_gaps": [r for r in read_json(directory / "metadata.json", {}).get("source_receipts", [])
                            if r.get("status") not in {"complete", "authoritative_empty"}], "run_state": state}
