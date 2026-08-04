from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import __version__
from .credentials import openreview_settings
from .claude_reads import MAX_CLAUDE_CONCURRENCY, claude_status, run_claude_reads
from .defaults import DEFAULT_CLAUDE_TIMEOUT_SECONDS, DEFAULT_CLAUDE_WORKERS
from .metadata import DEFAULT_ARXIV_AI_CATEGORIES, catalog, clean, validate_preprint_shard
from .channels import channel_for_spec
from .pipeline import build_shortlist, complete, finalize, finish_stage, run_fulltext, run_metadata
from .reading_artifacts import prepare_fast_batches, prepare_reads, validate_reads
from .storage import CACHE_ROOT, RUNS_ROOT, STATE_ROOT, WORK_ROOT, create_run, read_json, require_run, safe_write_target, write_json


def _command_exit_code(command: str, result: dict[str, Any]) -> int:
    """Partial/action-required states must not look like successful endpoints."""
    status = clean(result.get("status")).lower()
    accepted = {
        "doctor": {"ok"},
        "init-run": {"initialized"},
        "metadata": {"complete"},
        "fulltext": {"complete", "complete_with_gaps"},
        "prepare-reads": {"pending", "ready_for_validation"},
        "claude-reads": {"complete"},
        "prepare-fast-read-batches": {"ready"},
        "validate-reads": {"complete"},
        "complete": {"complete"},
        "finish-stage": {"complete"},
        "inspect": {"ok"},
    }
    if command in accepted:
        return 0 if status in accepted[command] else 2
    return 2 if status in {"error", "blocked", "temporarily_unresolved", "unavailable"} else 0


def initialize_run(*, parent_run_dir: Path | None = None, mode: str = "", question: str = "") -> dict[str, Any]:
    parent_payload: dict[str, Any] = {}
    if parent_run_dir is not None:
        parent = require_run(parent_run_dir, mutable=False)
        parent_state = read_json(parent / "run.json", None)
        if parent_state.get("status") != "complete":
            raise ValueError("parent-run-dir must be complete and immutable; continue an active run directly")
        artifact_names = ("plan.json", "metadata.json", "shortlist.json", "full_text_results.json", "read_artifacts.json", "evidence_cards.validated.json", "final_ranking.json", "recommendations.md")
        parent_plan = read_json(parent / "plan.json", {})
        parent_workflow = (parent_plan.get("workflow") if isinstance(parent_plan, dict) else {}) or {}
        inherited_settings = {}
        if (
            isinstance(parent_workflow, dict)
            and parent_workflow.get("user_disabled_claude") is True
            and parent_workflow.get("conversation_reading_preference_locked") is True
            and clean(parent_workflow.get("reading_preference_scope")).lower() == "conversation"
        ):
            inherited_settings = {
                "reading_preference": "codex_fast",
                "user_disabled_claude": True,
                "reading_preference_scope": "conversation",
                "conversation_reading_preference_locked": True,
            }
        parent_payload = {
            "parent_run_id": parent_state["run_id"],
            "parent_run_dir": str(parent),
            "available_parent_artifacts": {name: str(parent / name) for name in artifact_names if (parent / name).is_file()},
            **({"inherited_workflow_settings": inherited_settings} if inherited_settings else {}),
        }
    run_dir = create_run()
    continuation = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "research_mode": clean(mode) or "auto",
        "research_question": clean(question),
        **parent_payload,
    }
    write_json(run_dir / "continuation.json", continuation)
    state = read_json(run_dir / "run.json", {})
    state.update({"research_mode": continuation["research_mode"], "research_question": continuation["research_question"], **parent_payload})
    write_json(run_dir / "run.json", state)
    return {"status": "initialized", "run_id": run_dir.name, "run_dir": str(run_dir), "plan_path": str(run_dir / "plan.json"), "continuation": continuation}


def doctor() -> dict[str, Any]:
    dependencies = {
        name: importlib.util.find_spec(name) is not None
        for name in ("bs4", "dotenv", "filelock", "fitz", "openreview", "requests")
    }
    python_supported = sys.version_info >= (3, 10)
    openreview_config = openreview_settings()
    path_checks = {}
    for label, root in (("work_root", WORK_ROOT), ("runs_root", RUNS_ROOT), ("state_root", STATE_ROOT), ("cache_root", CACHE_ROOT)):
        try:
            target = safe_write_target(root)
            existing = target
            while not existing.exists() and existing != existing.parent:
                existing = existing.parent
            writable = existing.is_dir() and os.access(existing, os.W_OK | os.X_OK)
            if not writable:
                raise PermissionError(f"nearest existing parent is not writable: {existing}")
            path_checks[label] = {"ok": True, "path": str(target)}
        except (OSError, ValueError) as exc:
            path_checks[label] = {
                "ok": False,
                "path": str(root),
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
    ok = (
        python_supported
        and all(dependencies.values())
        and all(check["ok"] for check in path_checks.values())
    )
    claude = claude_status()
    return {
        "status": "ok" if ok else "error",
        "version": __version__,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "python_version_supported": python_supported,
        "standalone": True,
        "dependencies": dependencies,
        "paths": path_checks,
        "openreview": {
            "access_mode": "authenticated" if openreview_config["authenticated"] else "anonymous",
            "anonymous_fallback_enabled": True,
        },
        "claude": {**claude, "fallback": "three_direct_codex_batch_subagents"},
    }


def _metadata_reuse_audit(root: Path) -> dict[str, Any]:
    metadata = read_json(root / "metadata.json", {})
    source_receipts = metadata.get("source_receipts") if isinstance(metadata, dict) else []
    if not isinstance(source_receipts, list) or not source_receipts:
        return {"reusable": False, "status": "missing", "reasons": ["metadata_source_receipts_missing"]}
    audits = []
    for item in source_receipts:
        source = item.get("source") if isinstance(item, dict) and isinstance(item.get("source"), dict) else {}
        effective_source = item.get("effective_source") if isinstance(item.get("effective_source"), dict) else source
        source_type = clean(source.get("type")).lower()
        channel_id = clean(source.get("venue_id") or source.get("venue") or source_type).lower()
        if clean(item.get("status")).lower() == "authoritative_empty":
            audits.append({"channel": channel_id, "venue": channel_id, "reusable": True, "reason": "authoritative_empty"})
            continue
        if clean(item.get("status")).lower() != "complete":
            audits.append({
                "channel": channel_id,
                "venue": channel_id,
                "reusable": False,
                "reason": "source_receipt_not_complete",
            })
            continue
        try:
            channel = channel_for_spec(source)
            if source_type in {"arxiv", "biorxiv"}:
                start = date.fromisoformat(clean(effective_source.get("start_date")))
                end = date.fromisoformat(clean(effective_source.get("end_date")))
                if end < start:
                    raise ValueError("metadata source end_date precedes start_date")
                days = []
                cursor = start
                while cursor <= end:
                    days.append(cursor.isoformat())
                    cursor += timedelta(days=1)
                categories = (
                    [clean(value) for value in effective_source.get("categories") or DEFAULT_ARXIV_AI_CATEGORIES if clean(value)]
                    if source_type == "arxiv" else [""]
                )
                failures = []
                partition_count = 0
                for category in categories:
                    for day in days:
                        partition_count += 1
                        cache_path = channel.metadata_partition_cache_path(category, day) if category else channel.metadata_partition_cache_path(day)
                        payload = read_json(cache_path, {})
                        valid, cache_audit = validate_preprint_shard(
                            payload,
                            source=source_type,
                            day=day,
                            category=category or None,
                        )
                        reusable = bool(
                            valid
                            and payload.get("complete") is True
                            and payload.get("provisional") is not True
                        )
                        if not reusable and len(failures) < 10:
                            failures.append({
                                "cache_path": str(cache_path),
                                "day": day,
                                **({"category": category} if category else {}),
                                "cache_audit": cache_audit,
                            })
                audits.append({
                    "channel": channel.id,
                    "venue": channel.id,
                    "reusable": not failures,
                    "reason": "current_channel_contract" if not failures else "metadata_partition_contract_mismatch",
                    "partition_count": partition_count,
                    **({"failures": failures} if failures else {}),
                })
                continue
            cache_info = item.get("cache") if isinstance(item.get("cache"), dict) else {}
            cache_path = clean(cache_info.get("cache_path"))
            cache_payload = read_json(Path(cache_path), {}) if cache_path else {}
            valid, audit = channel.validate_cache(cache_payload, effective_source)
            audits.append({
                "channel": channel.id,
                "venue": channel.id,
                "year": (effective_source.get("years") or [None])[0],
                "reusable": bool(valid),
                "reason": "current_channel_contract" if valid else "metadata_cache_contract_mismatch",
                "cache_path": cache_path,
                "cache_audit": audit,
            })
        except (KeyError, TypeError, ValueError) as exc:
            audits.append({
                "channel": channel_id,
                "venue": channel_id,
                "reusable": False,
                "reason": "metadata_reuse_audit_error",
                "error_type": type(exc).__name__,
            })
    stale = [item for item in audits if not item.get("reusable")]
    return {
        "reusable": not stale,
        "status": "complete" if not stale else "stale",
        "sources": audits,
        "reasons": [f"{item.get('channel') or item.get('venue')}: {item.get('reason')}" for item in stale],
    }


def inspect_run(run_dir: Path) -> dict[str, Any]:
    root = require_run(run_dir, mutable=False)
    files = [{"path": str(path), "bytes": path.stat().st_size} for path in sorted(root.rglob("*")) if path.is_file()]
    reuse_audit = _metadata_reuse_audit(root)
    return {
        "status": "ok" if reuse_audit["reusable"] else "stale",
        "run_dir": str(root),
        "state": read_json(root / "run.json", {}),
        "reuse_audit": reuse_audit,
        "file_count": len(files),
        "files": files,
    }


def _compact_metadata_result(result: dict[str, Any]) -> dict[str, Any]:
    run_dir = Path(clean(result.get("run_dir")))
    receipts = result.get("source_receipts") if isinstance(result.get("source_receipts"), list) else []
    return {
        "schema_version": result.get("schema_version"),
        "run_id": result.get("run_id"),
        "run_dir": str(run_dir),
        "status": result.get("status"),
        "raw_count": result.get("raw_count"),
        "deduplicated_count": result.get("deduplicated_count"),
        "metadata_profile": result.get("metadata_profile"),
        "coverage_notice_count": len(result.get("coverage_notices") or []),
        "metadata_path": str(run_dir / "metadata.json"),
        "source_receipts": [
            {
                "index": row.get("index"),
                "venue": (row.get("source") or {}).get("venue_id") or (row.get("source") or {}).get("venue"),
                "year": ((row.get("source") or {}).get("years") or [None])[0],
                "status": row.get("status"),
                "paper_count": row.get("paper_count"),
                "cache_status": (row.get("cache") or {}).get("status"),
            }
            for row in receipts if isinstance(row, dict)
        ],
        "warnings": result.get("warnings") or [],
    }


def _compact_fulltext_result(result: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    return {
        "schema_version": result.get("schema_version"),
        "run_id": result.get("run_id"),
        "status": result.get("status"),
        "requested_count": result.get("requested_count"),
        "full_text_ready_count": result.get("full_text_ready_count"),
        "worker_count": result.get("worker_count"),
        "cooldown_requeue": result.get("cooldown_requeue") or {},
        "history_entry_path": result.get("history_entry_path"),
        "history_invocation_index": result.get("history_invocation_index"),
        "full_text_results_path": str(run_dir / "full_text_results.json"),
    }


def _execute(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "doctor":
        return doctor()
    if args.command == "init-run":
        return initialize_run(parent_run_dir=args.parent_run_dir, mode=args.mode, question=args.question)
    if args.command == "catalog":
        return catalog(args.query)
    if args.command == "metadata":
        return _compact_metadata_result(run_metadata(args.plan.resolve(), args.run_dir))
    if args.command == "shortlist":
        return build_shortlist(args.run_dir.resolve(), args.scores.resolve(), args.target)
    if args.command == "fulltext":
        directory = args.run_dir.resolve()
        return _compact_fulltext_result(run_fulltext(directory, args.workers), directory)
    if args.command == "prepare-reads":
        return prepare_reads(args.run_dir.resolve())
    if args.command == "claude-reads":
        return run_claude_reads(args.run_dir.resolve(), timeout_sec=args.timeout, only_failed=args.only_failed, workers=args.workers)
    if args.command == "prepare-fast-read-batches":
        return prepare_fast_batches(args.run_dir.resolve())
    if args.command == "validate-reads":
        return validate_reads(args.run_dir.resolve())
    if args.command == "finalize":
        return finalize(args.run_dir.resolve(), args.evidence_cards.resolve(), args.target)
    if args.command == "complete":
        return complete(args.run_dir.resolve(), args.recommendations.resolve())
    if args.command == "finish-stage":
        return finish_stage(args.run_dir.resolve(), args.stage)
    return inspect_run(args.run_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Standalone private service for the recommend-papers Codex skill")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor")
    initialize = sub.add_parser("init-run")
    initialize.add_argument("--parent-run-dir", type=Path)
    initialize.add_argument("--mode", choices=["auto", "comprehensive", "focused", "incremental", "metadata_only"], default="auto")
    initialize.add_argument("--question", default="")
    cat = sub.add_parser("catalog")
    cat.add_argument("--query", default="")
    meta = sub.add_parser("metadata")
    meta.add_argument("--plan", type=Path, required=True)
    meta.add_argument("--run-dir", type=Path, required=True)
    shortlist = sub.add_parser("shortlist")
    shortlist.add_argument("--run-dir", type=Path, required=True)
    shortlist.add_argument("--scores", type=Path, required=True)
    shortlist.add_argument("--target", type=int)
    full = sub.add_parser("fulltext")
    full.add_argument("--run-dir", type=Path, required=True)
    full.add_argument("--workers", type=int, default=8)
    prepare = sub.add_parser("prepare-reads")
    prepare.add_argument("--run-dir", type=Path, required=True)
    claude_reads = sub.add_parser("claude-reads")
    claude_reads.add_argument("--run-dir", type=Path, required=True)
    claude_reads.add_argument("--timeout", type=int, default=DEFAULT_CLAUDE_TIMEOUT_SECONDS)
    claude_reads.add_argument("--workers", type=int, default=DEFAULT_CLAUDE_WORKERS, help=f"Claude concurrency, capped at {MAX_CLAUDE_CONCURRENCY}")
    claude_reads.add_argument("--only-failed", action="store_true")
    fast_batches = sub.add_parser("prepare-fast-read-batches")
    fast_batches.add_argument("--run-dir", type=Path, required=True)
    validate = sub.add_parser("validate-reads")
    validate.add_argument("--run-dir", type=Path, required=True)
    final = sub.add_parser("finalize")
    final.add_argument("--run-dir", type=Path, required=True)
    final.add_argument("--evidence-cards", type=Path, required=True)
    final.add_argument("--target", type=int)
    done = sub.add_parser("complete")
    done.add_argument("--run-dir", type=Path, required=True)
    done.add_argument("--recommendations", type=Path, required=True)
    finish = sub.add_parser("finish-stage")
    finish.add_argument("--run-dir", type=Path, required=True)
    finish.add_argument("--stage", choices=["metadata", "shortlist", "fulltext", "reading"], required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = _execute(args)
    except Exception as exc:
        result = {
            "status": "error",
            "command": args.command,
            "error_type": type(exc).__name__,
            "message": str(exc)[:2000],
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return _command_exit_code(args.command, result)
