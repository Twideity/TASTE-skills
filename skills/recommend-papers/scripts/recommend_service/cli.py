from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .credentials import openreview_settings
from .claude_reads import MAX_CLAUDE_CONCURRENCY, claude_status, reader_configuration, run_claude_reads
from .defaults import DEFAULT_CLAUDE_TIMEOUT_SECONDS, DEFAULT_CLAUDE_WORKERS, DEFAULT_READING_PREFERENCE
from .metadata import DEFAULT_ARXIV_AI_CATEGORIES, catalog, clean, validate_plan, validate_preprint_shard
from .channels import channel_for_spec
from .pipeline import build_shortlist, complete, finalize, finish_stage, reasoned_decisions, run_fulltext, run_metadata, select_papers
from .pool import candidate_identity, candidate_records, freeze_pool, screen_view
from .reading_artifacts import fulltext_coverage, prepare_fast_batches, prepare_reads, validate_reads
from .storage import CACHE_ROOT, RUNS_ROOT, STATE_ROOT, WORK_ROOT, create_run, read_json, require_run, safe_write_target, stable_hash, write_json


def _command_exit_code(command: str, result: dict[str, Any]) -> int:
    """Partial/action-required states must not look like successful endpoints."""
    status = clean(result.get("status")).lower()
    accepted = {
        "doctor": {"ok"},
        "init-run": {"initialized"},
        "metadata": {"complete"},
        "fulltext": {"complete", "complete_with_gaps"},
        "originals": {"complete"},
        "announcements": {"complete"},
        "trace": {"ok"},
        "topic": {"ok", "complete"},
        "neighbors": {"complete"},
        "skim": {"ok"},
        "submission": {"ok"},
        "releases": {"ok"},
        "prepare-reads": {"pending", "ready_for_validation"},
        "claude-reads": {"complete"},
        "prepare-fast-read-batches": {"ready"},
        "prepare-codex-reads": {"ready"},
        "validate-reads": {"complete"},
        "complete": {"complete"},
        "finish-stage": {"complete"},
        "inspect": {"ok"},
    }
    if command == "fulltext" and result.get("requested_count", 0) and result.get("full_text_ready_count") == 0:
        return 2
    if command in accepted:
        return 0 if status in accepted[command] else 2
    return 2 if status in {"error", "blocked", "temporarily_unresolved", "unavailable"} else 0


def _available_artifacts(directory: Path, names: tuple[str, ...]) -> dict[str, str]:
    directory = directory.resolve()
    artifacts = {name: str(directory / name) for name in names if (directory / name).is_file()}
    mode = read_json(directory / "reading_mode.json", {})
    if not isinstance(mode, dict) or mode.get("mode") not in ("codex_fast_three_batches", "codex_fast_batches"):
        return artifacts
    manifest = directory / "codex_fast_batches.json"
    payload = read_json(manifest, {})
    if not isinstance(payload, dict) or payload.get("status") != "ready" or payload.get("reading_mode") != mode["mode"]:
        return artifacts
    artifacts[manifest.name] = str(manifest)
    for batch in payload.get("batches") or []:
        if not isinstance(batch, dict):
            continue
        for key in ("manifest_path", "result_path"):
            path = (directory / clean(batch.get(key))).resolve()
            if path.is_relative_to(directory) and path.is_file():
                artifacts[str(path.relative_to(directory))] = str(path)
    return artifacts


def _paper_note(directory: Path, identity: str) -> str | None:
    """Locate a recorded reading in a completed run; no claim about current versions."""
    mode = read_json(directory / "reading_mode.json", {}).get("mode")
    if mode == "external_claude_per_paper":
        reads = read_json(directory / "read_artifacts.json", {})
        for row in reads.get("items", []):
            if isinstance(row, dict) and row.get("identity") == identity:
                note = (directory / clean(row.get("read_path"))).resolve()
                if note.is_relative_to(directory.resolve()) and note.is_file():
                    return str(note)
        return None
    artifacts = _available_artifacts(directory, ("evidence_cards.validated.json",))
    for name, path in artifacts.items():
        if name == "evidence_cards.validated.json":
            cards = read_json(Path(path), {}).get("cards", [])
        elif name.endswith("_results.json"):
            cards = read_json(Path(path), [])
        else:
            continue
        if isinstance(cards, list) and any(isinstance(card, dict) and card.get("identity") == identity for card in cards):
            return path
    return None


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
                "reading_preference": "codex",
                "user_disabled_claude": True,
                "reading_preference_scope": "conversation",
                "conversation_reading_preference_locked": True,
            }
        parent_payload = {
            "parent_run_id": parent_state["run_id"],
            "parent_run_dir": str(parent),
            "available_parent_artifacts": _available_artifacts(parent, artifact_names),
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


def doctor(*, check_claude: bool = False) -> dict[str, Any]:
    dependencies = {
        name: importlib.util.find_spec(name) is not None
        for name in ("bs4", "dotenv", "filelock", "pymupdf", "openreview", "requests", "yaml")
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
    claude = ({**claude_status(), **reader_configuration()} if check_claude
              else {"status": "not_checked", "reason": "optional_external_reader"})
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
        "reading_default": DEFAULT_READING_PREFERENCE,
        "claude": claude,
    }


def _metadata_reuse_audit(root: Path) -> dict[str, Any]:
    state = read_json(root / "run.json", {})
    if not (root / "metadata.json").exists() and state.get("stage") == "initialized":
        return {"reusable": True, "status": "not_acquired", "next_stage": "metadata" if (root / "plan.json").exists() else "plan", "reasons": []}
    metadata = read_json(root / "metadata.json", {})
    run_created = clean(read_json(root / "run.json", {}).get("created_at"))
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
            if source_type in {"arxiv", "biorxiv"} and not (source_type == "arxiv" and (clean(source.get("query")) or source.get("date_field") == "updated")):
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
                        # A current-day snapshot can support this run's reading,
                        # but a later acquisition must not silently replace it.
                        details = (item.get("cache") or {}).get("details") or {}
                        fetched_at = clean(payload.get("fetched_at"))
                        if valid and payload.get("provisional") is True and details.get("coverage_scope") == "snapshot":
                            reusable = bool(run_created and run_created <= fetched_at <= clean(metadata.get("generated_at")))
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
    plan = read_json(root / "plan.json", {})
    usable_with_gaps = bool(
        stale and (plan.get("workflow") or {}).get("allow_partial_sources") is True
        and metadata.get("status") == "complete_with_gaps" and metadata.get("papers")
        and metadata.get("plan_fingerprint") == stable_hash(plan)
        and all(item.get("reason") == "source_receipt_not_complete" for item in stale)
    )
    return {
        "reusable": not stale,
        "usable_with_gaps": usable_with_gaps,
        "status": "complete" if not stale else "stale",
        "sources": audits,
        "reasons": [f"{item.get('channel') or item.get('venue')}: {item.get('reason')}" for item in stale],
    }


def inspect_run(run_dir: Path) -> dict[str, Any]:
    root = require_run(run_dir, mutable=False)
    files = [{"path": str(path), "bytes": path.stat().st_size} for path in sorted(root.rglob("*")) if path.is_file()]
    reuse_audit = _metadata_reuse_audit(root)
    fulltext = read_json(root / "full_text_results.json", {})
    shortlist = read_json(root / "shortlist.json", {})
    return {
        "status": "ok" if reuse_audit["reusable"] or reuse_audit.get("usable_with_gaps") else "stale",
        "run_dir": str(root),
        "state": read_json(root / "run.json", {}),
        "reuse_audit": reuse_audit,
        **({"fulltext_coverage": fulltext_coverage(fulltext, shortlist)}
           if fulltext and fulltext.get("shortlist_fingerprint") == stable_hash(shortlist) else {}),
        "file_count": len(files),
        "files": files,
    }


def _inventory_rows(inventory):
    if (isinstance(inventory, dict) and inventory.get("source") == "crossref"
            and isinstance(inventory.get("candidates"), list) and "registry_total" in inventory):
        return inventory["candidates"]
    if not isinstance(inventory, dict) or not isinstance(inventory.get("papers"), list):
        raise ValueError("Expected a saved metadata inventory containing a papers list")
    return inventory["papers"]


def _edition_inventory(venue, year, *, fetch):
    from .defaults import METADATA_CACHE_MAX_AGE_DAYS
    from .metadata import fetch_source

    spec = {"type": "venue", "venue_id": venue.lower(), "years": [int(year)], "allow_metadata_gaps": True}
    channel = channel_for_spec(spec)
    if channel.kind != "conference":
        raise ValueError(f"Expected a conference edition: {venue}:{year}")
    path = channel.metadata_cache_path(spec)
    if not fetch:
        inventory = read_json(path, {})
        valid, audit = channel.validate_cache(inventory, spec) if isinstance(inventory, dict) and inventory else (False, {})
        if valid:
            return inventory, path
        reason = audit.get("reason", "invalid catalog") if inventory else "no local catalog"
        raise ValueError(f"{venue}:{year}: {reason}. Run candidates {venue}:{year} --fetch to acquire this edition locally.")
    rows, result = fetch_source(spec, policy="reuse", max_age_days=METADATA_CACHE_MAX_AGE_DAYS)
    if result["status"] == "not_cached_partial":
        # A secondary index can supply screenable records without proving edition coverage.
        path = path.with_suffix(".partial.json")
        inventory = {"status": "partial", "source": spec, "fetched_at": result["fetched_at"],
                     "receipt": result["details"], "papers": rows}
        write_json(path, inventory)
    else:
        path = Path(result["cache_path"])
        inventory = read_json(path, None)
    return inventory, path


_HAN_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]+")


def _search_text(value):
    # Index Han characters without requiring spaces in the author's or reader's wording.
    return _HAN_RUN.sub(lambda match: " " + " ".join(match[0]) + " ", value)


def _phrase_alternatives(phrases):
    separator = r"[\s‐‑–-]+"
    alternatives = []
    for phrase in phrases:
        words = re.split(separator, _search_text(phrase).strip())
        if not any(words):
            raise ValueError("Supply a nonempty search phrase")
        alternatives.append(separator.join(map(re.escape, words)))
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)


def _screening_key(row):
    # Only an identified record with the same source/version and readable abstract
    # can be moved behind the new leads. A title match or search excerpt is weaker.
    url = row.get("url") or ""
    identity = row.get("identity") or row.get("mcp_id") or url
    abstract = row.get("abstract")
    if not identity or str(identity).startswith("title:") or not abstract or not row.get("title"):
        return None
    # A new decision, correction or linked version can change the reading with
    # exactly the same title and abstract. Ignore retrieval and screening bookkeeping.
    evidence = candidate_records([row], abstracts=False)[0]
    for key in ("identity", "snapshot_as_of", "mcp_id", "discovery_source_indices", "query_match",
                "screening_decision", "selection_reason"):
        evidence.pop(key, None)
    return identity, abstract, stable_hash(evidence)


def _screened_candidates(rows, paths, *, selected):
    decisions, _, conflicts = reasoned_decisions(rows, paths, identity_of=candidate_identity)
    counts = Counter(row["decision"] for row in decisions.values())
    records = []
    for row in rows:
        key = candidate_identity(row)
        decision = decisions.get(key)
        if selected:
            if decision and decision["decision"] in selected:
                records.append({**row, "identity": key, "screening_decision": decision["decision"],
                                "selection_reason": decision["reason"]})
        elif decision is None:
            records.append({**row, "identity": key})
    summary = {"inventory_records": len(rows), "read": counts["read"], "defer": counts["defer"],
               "exclude": counts["exclude"], "unreviewed": len(rows) - len(decisions)}
    if conflicts:
        summary["ambiguous_identities"] = sorted(conflicts)
    return records, summary


def _candidate_page(rows, offset, limit, *, abstracts, prior=(), priority=None, screen=None):
    comparison = {}
    if prior:
        seen = set()
        for path in prior:
            seen.update(_screening_key(row) for row in _inventory_rows(read_json(path, None)))
        seen.discard(None)
        fresh, repeated = [], []
        for row in rows:
            if _screening_key(row) in seen:
                repeated.append(row)
            else:
                fresh.append(row)
        rows = fresh + repeated
        comparison = {"new_or_unconfirmed": len(fresh), "repeated_records": len(repeated)}
    if priority is not None:
        buckets = {}
        for row in rows:
            buckets.setdefault(priority(row), []).append(row)
        rows = []
        bands = []
        for count in sorted(buckets, reverse=True):
            group = buckets[count]
            bands.append({"groups_matched": count, "offset": len(rows), "records": len(group)})
            rows.extend(group)
        comparison["priority_bands"] = bands
    if not 0 <= offset <= len(rows):
        raise ValueError(f"Offset must be between 0 and {len(rows)} for this inventory")
    if limit is None:
        limit = len(rows) if screen is not None else 30
    page = rows[offset:offset + limit]
    if screen is None:
        content = {"shown": len(page), "candidates": candidate_records(page, abstracts=abstracts)}
    else:
        content = screen_view(page, screen)
    end = offset + (content["shown"] if "shown" in content else content["exported"])
    return {**comparison, "matched": len(rows), "offset": offset,
            "next_offset": end if end < len(rows) else None, **content}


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
                "type": (row.get("source") or {}).get("type"),
                "date_field": (row.get("source") or {}).get("date_field"),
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
        "fulltext_coverage": fulltext_coverage(result, read_json(run_dir / "shortlist.json", {})),
        "source_gaps": result.get("source_gaps") or [],
    }


def _compact_stage_result(result: dict[str, Any], run_dir: Path, artifact: str) -> dict[str, Any]:
    """Keep full evidence on disk; do not flood the controlling agent with abstracts."""
    bulk = {"papers", "items", "pending", "restored", "scores"}
    compact = {key: value for key, value in result.items() if key not in bulk}
    compact["artifact_path"] = str(run_dir.resolve() / artifact)
    if isinstance(result.get("unreviewed_identities"), list):
        compact["unreviewed_count"] = len(result["unreviewed_identities"])
        compact.pop("unreviewed_identities", None)
    if isinstance(result.get("decisions"), list):
        compact["screened_count"] = len(result["decisions"])
        compact.pop("decisions", None)
    return compact


def _execute(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "doctor":
        return doctor(check_claude=args.check_claude)
    if args.command == "init-run":
        return initialize_run(parent_run_dir=args.parent_run_dir, mode=args.mode, question=args.question)
    if args.command == "runs":
        entries = []
        needle = clean(args.query).lower()
        paper = clean(getattr(args, "read_paper", ""))
        if paper.lower().startswith(("doi:", "10.")):
            paper = "doi:" + paper.lower().removeprefix("doi:")
        for path in sorted(RUNS_ROOT.glob("*/run.json"), reverse=True):
            state = read_json(path, {})
            if not isinstance(state, dict) or not state.get("run_id"):
                continue
            if paper:
                if state.get("status") != "complete" or state.get("stage") not in {"reading_complete", "complete"}:
                    continue
                note = _paper_note(path.parent, paper)
                if note is None:
                    continue
            if needle and needle not in clean(state.get("research_question")).lower():
                papers = read_json(path.parent / "metadata.json", {}).get("papers") or []
                if not any(needle in clean(p.get("title")).lower() or needle in clean(p.get("identity")).lower() for p in papers):
                    continue
            entries.append({key: state.get(key) for key in ("run_id", "research_question", "status", "stage", "updated_at", "counts")})
            entries[-1]["run_dir"] = str(path.parent)
            if paper:
                entries[-1].update(paper_identity=paper, note_path=note)
            else:
                entries[-1]["available_artifacts"] = _available_artifacts(path.parent, ("metadata.json", "read.md", "recommendations.md"))
            if len(entries) >= args.limit:
                break
        return {"status": "ok", "runs": entries, "query": paper or args.query}
    if args.command == "check-plan":
        plan = validate_plan(read_json(args.plan, {}))
        return {"status": "valid", "source_count": len(plan["sources"]), "plan": plan}
    if args.command == "neighbors":
        if args.source == "semantic-scholar":
            from .citing_papers import citing_papers
            if args.relation == "references":
                raise ValueError("Semantic Scholar neighbors supports --relation citations")
            return citing_papers(args.id, args.since, args.until, args.page_size)
        if args.since or args.until or args.page_size != 100:
            raise ValueError("--since, --until and --page-size apply to Semantic Scholar citations")
        from .channels.europepmc import neighbors
        return neighbors(args.source, args.id, args.relation or "references", refresh=args.refresh)
    if args.command == "pmc-files":
        from .pmc_cloud import article_files
        return article_files(args.pmcid, args.doi, labels=args.labels)
    if args.command == "releases":
        from .hub_releases import releases
        return releases(args.ids, args.kind, args.search, args.limit)
    if args.command == "skim":
        from .arxiv_skim import skim
        return skim(args.ids, args.focus, check_status=args.check_status)
    if args.command == "trace":
        from .arxiv_trace import trace
        return trace(args.paper, args.terms, args.table, references=args.references)
    if args.command == "originals":
        from .originals import originals
        return originals(args.ids, layout=args.layout, inventories=args.inventory, attachments=args.attachments)
    if args.command == "pool":
        return freeze_pool(args.inputs, args.output)
    if args.command == "submission":
        from .channels.openreview_submissions import submissions
        return submissions(args.notes)
    if args.command == "publication":
        from .journals import publication_lookup
        return publication_lookup(args.title, args.author)
    if args.command == "candidates":
        locator = str(args.metadata_path)
        if getattr(args, "abstracts", False):
            from . import cvf
            if not cvf.VOLUME.fullmatch(locator):
                raise ValueError("candidates --abstracts requires an official CVF volume URL")
        decision_paths = getattr(args, "remaining", None)
        selected = ()
        for option, dispositions in (("follow_up", ("read", "defer")), ("deferred", ("defer",))):
            if paths := getattr(args, option, None):
                decision_paths, selected = paths, dispositions
        edition = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*):(\d{4})", locator)
        fetch = getattr(args, "fetch", False)
        if fetch and not edition:
            raise ValueError("candidates --fetch requires VENUE:YEAR")
        if fetch and decision_paths:
            raise ValueError("Use the saved metadata_path for screening decisions so every batch uses the same inventory")
        if edition:
            inventory, path = _edition_inventory(*edition.groups(), fetch=fetch)
        elif "://" in locator:
            if decision_paths:
                raise ValueError("Use the saved metadata_path for screening decisions so every batch uses the same inventory")
            from . import cvf, pmlr
            from .channels import anthology
            if cvf.VOLUME.fullmatch(locator) or cvf.PAPER.fullmatch(locator):
                inventory, path = cvf.inventory(locator, abstracts=getattr(args, "abstracts", False))
            else:
                source = pmlr if pmlr.VOLUME.fullmatch(locator) else anthology
                inventory, path = source.volume_inventory(locator)
        else:
            path = Path(locator)
            inventory = read_json(path, None)
        rows = _inventory_rows(inventory)
        search = {}
        if decision_paths is not None:
            rows, search["screening"] = _screened_candidates(rows, decision_paths, selected=selected)
        first = getattr(args, "first", None)
        groups = first or getattr(args, "match", None)
        priority = None
        if groups:
            # Alternatives within one group can match either field. Never join the title to the abstract.
            matchers = [_phrase_alternatives(phrases) for phrases in groups]
            search.update(searched_records=len(rows), match_groups=groups,
                          without_full_abstract=sum(not row.get("abstract") for row in rows))
            def matched_groups(row):
                texts = [row.get("title") or "", row.get("abstract") or row.get("abstract_excerpt") or ""]
                cited = row.get("cited_reference")
                if isinstance(cited, dict) and isinstance(cited.get("text"), str):
                    texts.append(cited["text"])
                if selected:
                    texts.append(row["selection_reason"])
                texts = [_search_text(value) for value in texts]
                return sum(any(pattern.search(value) for value in texts) for pattern in matchers)
            if first:
                priority = matched_groups
            else:
                rows = [row for row in rows if matched_groups(row) == len(groups)]
        proof = inventory.get("receipt") or {}
        registry_page = inventory.get("source") == "crossref" and "registry_total" in inventory
        return {"status": "ok", "metadata_path": str(path), **search,
                "inventory_status": "ranked_page" if registry_page else inventory.get("status") or proof.get("status") or "unknown",
                **{k: inventory.get(k, proof.get(k)) for k in ("fetched_at", "adapter", "coverage_scope", "coverage_notices", "record_gaps", "missing_abstract_count", "detail_counts",
                                                                "abstract_gap_count", "official_abstract_unavailable_count", "metadata_field_gaps", "exhaustion_proof")
                   if k in inventory or k in proof},
                **({"registry_total": inventory["registry_total"]} if registry_page else {}),
                "snapshot_as_of": inventory.get("generated_at") or proof.get("snapshot_as_of") or inventory.get("snapshot_as_of") or inventory.get("fetched_at"),
                **({"oldest_snapshot_as_of": proof["oldest_snapshot_as_of"]} if "oldest_snapshot_as_of" in proof else {}),
                **_candidate_page(rows, args.offset, args.limit, abstracts=True, prior=getattr(args, "prior", ()),
                                  priority=priority, screen=getattr(args, "screen", None))}
    if args.command == "announcements":
        from .arxiv_announcements import announcements
        return announcements(args.category, args.since, args.until, replacements=args.replacements)
    if args.command == "topic":
        from .metadata import fetch_source
        spec = {"type": args.source, "query": args.query, "start_date": args.since, "end_date": args.until}
        if getattr(args, "phrase_words", False):
            if args.source != "datacite-arxiv":
                raise ValueError("--phrase-words requires --source datacite-arxiv")
            spec["phrase_words"] = True
        if not clean(args.query):
            raise ValueError("Supply a native topic query")
        sample = getattr(args, "sample", None)
        cursor = getattr(args, "cursor", None)
        if cursor is not None and (args.source != "crossref" or not cursor.strip()):
            raise ValueError("--cursor requires a Crossref continuation token")
        abstracts = getattr(args, "abstracts", None)
        if sample and args.source not in {"arxiv", "datacite-arxiv"}:
            raise ValueError("--sample is available for the arXiv and DataCite arXiv indexes")
        if args.source == "crossref":
            from .journals import crossref_topic
            return crossref_topic(args.query, args.since, args.until, args.limit, args.abstracts, cursor or "*")
        from . import datacite_arxiv
        native_error = None
        if args.source != datacite_arxiv.SOURCE:
            try:
                if sample:
                    from .channels.arxiv import sample_topic
                    return sample_topic(spec, sample, args.limit, abstracts)
                rows, result = fetch_source(spec, policy="refresh" if args.refresh else "reuse", max_age_days=1)
            except Exception as exc:
                if args.source != "arxiv" or not datacite_arxiv.native_unavailable(exc):
                    raise
                from .http import redact_message
                native_error = {"source": "arxiv", "error_type": type(exc).__name__, "message": redact_message(exc)}
                if getattr(exc, "response", None) is not None:
                    native_error["status_code"] = exc.response.status_code
        if args.source == datacite_arxiv.SOURCE or native_error:
            try:
                rows, proof = datacite_arxiv.topic(spec, sample=sample, limit=args.limit, refresh=args.refresh)
            except ValueError as exc:
                if not native_error:
                    raise
                return {"status": "unavailable", "source": "arxiv", "query": args.query,
                        "native_error": native_error, "datacite_error": str(exc)}
            return {**proof, **({"native_error": native_error} if native_error else {}),
                    **_candidate_page(rows, 0, args.limit, abstracts=bool(abstracts) if sample else abstracts is not False)}
        proof = result["details"]
        return {"status": proof["status"], "source": args.source, "query": args.query,
                "snapshot_as_of": proof["snapshot_as_of"], "exhaustion_proof": proof["exhaustion_proof"],
                "metadata_path": proof["cache_path"],
                **({"oldest_snapshot_as_of": proof["oldest_snapshot_as_of"]} if "oldest_snapshot_as_of" in proof else {}),
                **_candidate_page(rows, 0, args.limit, abstracts=getattr(args, "abstracts", None) is not False)}
    if args.command == "catalog":
        return catalog(args.query)
    if args.command == "metadata":
        return _compact_metadata_result(run_metadata(args.plan.resolve(), args.run_dir))
    if args.command == "shortlist":
        result = build_shortlist(args.run_dir.resolve(), args.scores.resolve(), args.target)
        return _compact_stage_result(result, args.run_dir, "shortlist.json")
    if args.command == "select-papers":
        result = select_papers(args.run_dir.resolve(), args.selection.resolve())
        return _compact_stage_result(result, args.run_dir, "shortlist.json")
    if args.command == "select-submissions":
        from .channels.openreview_submissions import select_for_reading
        return select_for_reading(args.run_dir.resolve(), args.ids, all_submissions=args.all)
    if args.command == "fulltext":
        directory = args.run_dir.resolve()
        result = run_fulltext(directory, args.workers, args.candidates) if args.candidates else run_fulltext(directory, args.workers)
        return _compact_fulltext_result(result, directory)
    if args.command == "prepare-reads":
        return _compact_stage_result(prepare_reads(args.run_dir.resolve()), args.run_dir, "reading_queue.json")
    if args.command == "claude-reads":
        return _compact_stage_result(run_claude_reads(args.run_dir.resolve(), timeout_sec=args.timeout, only_failed=args.only_failed, workers=args.workers), args.run_dir, "claude_read_results.json")
    if args.command in {"prepare-codex-reads", "prepare-fast-read-batches"}:
        return prepare_fast_batches(args.run_dir.resolve(), batch_count=args.batch_count)
    if args.command == "validate-reads":
        return _compact_stage_result(validate_reads(args.run_dir.resolve()), args.run_dir, "read_artifacts.json")
    if args.command == "finalize":
        return finalize(args.run_dir.resolve(), args.evidence_cards.resolve(), args.target)
    if args.command == "complete":
        return complete(args.run_dir.resolve(), args.recommendations.resolve())
    if args.command == "finish-stage":
        return finish_stage(args.run_dir.resolve(), args.stage, args.report) if args.report else finish_stage(args.run_dir.resolve(), args.stage)
    return inspect_run(args.run_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Standalone private service for the recommend-papers Codex skill")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor_parser = sub.add_parser("doctor")
    doctor_parser.add_argument("--check-claude", action="store_true", help="Also check the optional external reader")
    initialize = sub.add_parser("init-run")
    initialize.add_argument("--parent-run-dir", type=Path)
    initialize.add_argument("--mode", choices=["auto", "comprehensive", "focused", "incremental", "metadata_only"], default="auto")
    initialize.add_argument("--question", default="")
    history = sub.add_parser("runs", help="Find prior research runs across conversations")
    lookup = history.add_mutually_exclusive_group()
    lookup.add_argument("--query", default="")
    lookup.add_argument("--read-paper", help="Find completed runs with a reading record for this exact identity or DOI")
    history.add_argument("--limit", type=int, choices=range(1, 101), default=10)
    submission = sub.add_parser("submission", help="Check the current status and PDF revision of known public OpenReview API-v2 submissions")
    submission.add_argument("notes", nargs="+", help="Exact note ID, OpenReview candidate identity, or official forum/PDF URL")
    publication = sub.add_parser("publication", help="Check a known preprint's title and authors against Crossref publication records")
    publication.add_argument("--title", required=True)
    publication.add_argument("--author", action="append", required=True, help="Known full author name in given/family order; repeat as needed")
    pool = sub.add_parser("pool", help="Freeze saved discovery inventories and pages for offline screening")
    pool.add_argument("inputs", type=Path, nargs="+", metavar="INPUT")
    pool.add_argument("--output", type=Path, required=True, help="New frozen metadata file")
    candidates = sub.add_parser("candidates", help="Screen a publisher volume or page through saved metadata offline")
    candidates.add_argument("metadata_path", help="Saved metadata JSON, VENUE:YEAR, a CVF volume or paper URL, or a PMLR / ACL Anthology volume URL")
    candidates.add_argument("--fetch", action="store_true", help="Use the local crawler when the conference catalog is missing, invalid or past its cache lifetime")
    candidates.add_argument("--abstracts", action="store_true", help="Fetch abstracts for the entire CVF volume, resuming saved paper details")
    candidates.add_argument("--prior", nargs="+", type=Path, default=[], metavar="PATH",
                            help="Show new or unconfirmed records before repeated records from these saved inventories; keep every row")
    screen_view = candidates.add_mutually_exclusive_group()
    screen_view.add_argument("--remaining", nargs="*", type=Path, metavar="FILE",
                             help="Page records without a decision. Deferred papers still need follow-up.")
    screen_view.add_argument("--follow-up", nargs="+", type=Path, metavar="FILE",
                             help="Page read/defer records with their reasons; --match also searches those reasons.")
    screen_view.add_argument("--deferred", nargs="+", type=Path, metavar="FILE",
                             help="Show only unresolved leads and the reason each needs an original")
    keywords = candidates.add_mutually_exclusive_group()
    keywords.add_argument("--match", nargs="+", action="append", metavar="PHRASE",
                          help="Match any phrase in this group; repeat for an additional required group")
    keywords.add_argument("--first", nargs="+", action="append", metavar="PHRASE",
                          help="Show records matching more groups first; keep and page through every record, including zero matches")
    candidates.add_argument("--offset", type=int, default=0)
    candidates.add_argument("--limit", type=int, choices=range(1, 101), help="Maximum records (default: 30 for a preview; all for --screen)")
    candidates.add_argument("--screen", nargs="?", const=Path("-"), type=Path, metavar="FILE.jsonl",
                            help="Read one compact page of complete abstracts; supply a new file to export all reading ranges")
    recent = sub.add_parser("announcements", help="Save new and cross-listed arXiv papers by official recent category listing date")
    recent.add_argument("category", help="One arXiv category, such as cs.CL")
    recent.add_argument("--since", required=True)
    recent.add_argument("--until", default=datetime.now(timezone.utc).date().isoformat(), help="End date (defaults to the current UTC date)")
    recent.add_argument("--replacements", action="store_true", help="Read replacements only from the latest daily listing")
    topic = sub.add_parser("topic", help="Preview one native topic query using its existing channel and cache, without creating a run")
    topic.add_argument("--source", required=True, choices=("arxiv", "datacite-arxiv", "europepmc", "crossref"))
    topic.add_argument("--query", required=True)
    topic.add_argument("--since", required=True)
    topic.add_argument("--until", default=datetime.now(timezone.utc).date().isoformat(), help="End date (defaults to the current UTC date)")
    topic.add_argument("--limit", type=int, choices=range(1, 101), default=20, help="Maximum titles displayed; Crossref requests one ranked page")
    topic.add_argument("--sample", choices=["recent", "relevance"], help="Read one index page (DataCite recent sorts by registry publication date)")
    topic.add_argument("--cursor", help="Read the next Crossref page with the same query, dates and page size")
    topic.add_argument("--abstracts", action=argparse.BooleanOptionalAction, default=None, help="Show full abstracts (default for complete inventories)")
    topic.add_argument("--refresh", action="store_true", help="Recheck the index instead of reusing a recent snapshot")
    topic.add_argument("--phrase-words", action="store_true", help="On DataCite search all words of each quoted phrase in the same field, in any order; label the added candidates")
    files = sub.add_parser("pmc-files", help="List deposited full texts, figures and supplementary files by PMC version")
    releases = sub.add_parser("releases", help="Show public Hugging Face repositories by retained paper, one index query per distinct arXiv ID")
    releases.add_argument("ids", nargs="+", help="arXiv IDs or URLs")
    releases.add_argument("--kind", choices=["models", "datasets"], default="models")
    releases.add_argument("--search", default="", help="Optional repository name filter")
    releases.add_argument("--limit", type=int, default=100, help="Maximum repositories per paper on this page")
    skim = sub.add_parser("skim", help="Screen arXiv originals using HTML sections or a verified PDF")
    skim.add_argument("ids", nargs="+", help="arXiv IDs or official arXiv URLs")
    skim.add_argument("--focus", nargs="+", default=[], help="Phrases to locate in HTML passages and table rows or on PDF pages")
    skim.add_argument("--check-status", action="store_true", help="Check these versions and the latest version against the official arXiv submission history")
    trace = sub.add_parser("trace", help="Find passages and links in a local PDF or an arXiv HTML original")
    trace.add_argument("paper", help="Local PDF path or arXiv ID/URL")
    trace.add_argument("--references", action="store_true", help="Export the works cited by selected arXiv paragraphs and exhibits for candidates or pool")
    trace.add_argument("--table", nargs="*", metavar="NUMBER",
                       help="List captions, return numbered tables (--table 2 3), or place terms before --table to return tables containing every term")
    trace.add_argument("terms", nargs="*", help="Alternative literal phrases, including a cited paper title or method")
    originals = sub.add_parser("originals", help="Read arXiv and proceedings papers, journal DOIs or Europe PMC records")
    originals.add_argument("ids", nargs="+", help="arXiv IDs, journal DOIs, Europe PMC records or supported publisher paper URLs. Pin an arXiv version for offline reuse.")
    originals.add_argument("--attachments", action="store_true", help="Check for supplementary files and download supported attachments from their declared sources")
    originals.add_argument("--inventory", type=Path, action="append", default=[], help="Reuse exact versioned arXiv records from this saved inventory; repeat for multiple sources")
    originals.add_argument("--layout", action="store_true", help="Also write searchable text with physical page numbers and approximate PDF layout")
    files.add_argument("--labels", action="store_true", help="Read the checksum-verified article XML for explicit supplement and figure roles")
    files.add_argument("--pmcid", required=True)
    files.add_argument("--doi", default="", help="When known, restrict deposits to this exact DOI")
    check_plan = sub.add_parser("check-plan", help="Validate a plan without acquiring metadata")
    check_plan.add_argument("--plan", type=Path, required=True)
    graph = sub.add_parser("neighbors", help="Find citing papers in Semantic Scholar, or references/citations in Europe PMC")
    graph.add_argument("--source", required=True)
    graph.add_argument("--id", required=True)
    graph.add_argument("--relation", choices=["references", "citations"])
    graph.add_argument("--refresh", action="store_true")
    graph.add_argument("--since", help="Earliest indexed date to retain (YYYY-MM-DD)")
    graph.add_argument("--until", help="Latest indexed date to retain (YYYY-MM-DD)")
    graph.add_argument("--page-size", type=int, default=100, help="Semantic Scholar citation records per request (1–1000)")
    cat = sub.add_parser("catalog")
    cat.add_argument("--query", default="")
    meta = sub.add_parser("metadata")
    meta.add_argument("--plan", type=Path, required=True)
    meta.add_argument("--run-dir", type=Path, required=True)
    selection = sub.add_parser("select-submissions", help="Select exact public submission IDs (or all) for acquisition without relevance scores")
    selection.add_argument("--run-dir", type=Path, required=True)
    selection_mode = selection.add_mutually_exclusive_group(required=True)
    selection_mode.add_argument("--ids", nargs="+")
    selection_mode.add_argument("--all", action="store_true")
    shortlist = sub.add_parser("shortlist")
    shortlist.add_argument("--run-dir", type=Path, required=True)
    shortlist.add_argument("--scores", type=Path, required=True)
    shortlist.add_argument("--target", type=int)
    paper_selection = sub.add_parser("select-papers", help="Select papers with evidence-specific reasons instead of numerical ranking")
    paper_selection.add_argument("--run-dir", type=Path, required=True)
    paper_selection.add_argument("--selection", type=Path, required=True)
    full = sub.add_parser("fulltext")
    full.add_argument("--run-dir", type=Path, required=True)
    full.add_argument("--workers", type=int, default=8)
    full.add_argument("--candidates", type=Path, help="Public full-text candidates keyed by shortlisted paper identity")
    prepare = sub.add_parser("prepare-reads")
    prepare.add_argument("--run-dir", type=Path, required=True)
    claude_reads = sub.add_parser("claude-reads")
    claude_reads.add_argument("--run-dir", type=Path, required=True)
    claude_reads.add_argument("--timeout", type=int, default=DEFAULT_CLAUDE_TIMEOUT_SECONDS)
    claude_reads.add_argument("--workers", type=int, default=DEFAULT_CLAUDE_WORKERS, help=f"Claude concurrency, capped at {MAX_CLAUDE_CONCURRENCY}")
    claude_reads.add_argument("--only-failed", action="store_true")
    fast_batches = sub.add_parser("prepare-codex-reads", aliases=["prepare-fast-read-batches"])
    fast_batches.add_argument("--run-dir", type=Path, required=True)
    fast_batches.add_argument("--batch-count", type=int, default=None, help="Defaults to one group read directly by Codex; split only when useful")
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
    finish.add_argument("--report", type=Path, help="Preserve the user-facing synthesis and any externally verified sources with this run")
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
