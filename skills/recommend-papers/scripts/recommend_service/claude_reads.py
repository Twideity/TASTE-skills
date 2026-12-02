from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .defaults import DEFAULT_CLAUDE_TIMEOUT_SECONDS, DEFAULT_CLAUDE_WORKERS, DEFAULT_CLAUDE_API_TIMEOUT_SECONDS, DEFAULT_CLAUDE_API_RETRIES
from .metadata import clean
from .storage import now_iso, read_json, require_run, update_run, write_json, write_text
from .reading_artifacts import _deep_read_prompt, _fingerprints, _normalize_read_artifacts, _reading_workflow, validate_reads

MAX_CLAUDE_CONCURRENCY = 16
_READER_SERVICE_ENV = {
    "CLAUDE_CODE_MAX_RETRIES": str(DEFAULT_CLAUDE_API_RETRIES),
    "API_TIMEOUT_MS": str(DEFAULT_CLAUDE_API_TIMEOUT_SECONDS * 1000),
}
if not 1 <= DEFAULT_CLAUDE_WORKERS <= MAX_CLAUDE_CONCURRENCY:
    raise RuntimeError("Default Claude workers must be between 1 and 16")
_READER_SECRET_ENV = {
    "OPENREVIEW_USERNAME", "OPENREVIEW_PASSWORD",
    "RECOMMEND_PAPERS_OPENREVIEW_ENV_FILE",
    "OPENALEX_API_KEY", "OPENAIRE_ACCESS_TOKEN",
    "SEMANTIC_SCHOLAR_API_KEY", "S2_API_KEY",
}
_READER_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "read_markdown": {"type": "string"},
        "receipt": {
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "paper_id": {"type": "string"},
                "title": {"type": "string"},
                "source": {"type": "string"},
                "subagent_deep_read": {"type": "boolean"},
                "article_markdown_path": {"type": "string"},
                "deep_read_audit": {"type": "object"},
            },
            "required": [
                "status", "paper_id", "title", "source",
                "subagent_deep_read", "article_markdown_path",
                "deep_read_audit",
            ],
            "additionalProperties": True,
        },
    },
    "required": ["read_markdown", "receipt"],
    "additionalProperties": False,
}


def find_claude() -> str:
    explicit = clean(os.environ.get("CLAUDE_PATH"))
    if explicit and Path(explicit).expanduser().is_file():
        return str(Path(explicit).expanduser().resolve())
    return shutil.which("claude") or ""


def claude_status() -> dict[str, Any]:
    claude = find_claude()
    if not claude:
        return {"available": False, "installed": False, "authenticated": False, "path": "", "reason": "claude_cli_not_found"}
    if clean(os.environ.get("ANTHROPIC_API_KEY")):
        return {"available": True, "installed": True, "authenticated": True, "path": claude, "auth_method": "environment_api_key"}
    try:
        process = subprocess.run([claude, "auth", "status", "--json"], text=True, encoding="utf-8", capture_output=True, timeout=15, check=False)
        payload = json.loads(process.stdout) if process.stdout.strip() else {}
        authenticated = process.returncode == 0 and payload.get("loggedIn") is True
        return {
            "available": authenticated,
            "installed": True,
            "authenticated": authenticated,
            "path": claude,
            "auth_method": clean(payload.get("authMethod") or "none"),
            "reason": "" if authenticated else "claude_not_authenticated",
        }
    except Exception as exc:
        return {"available": False, "installed": True, "authenticated": False, "path": claude, "reason": "claude_auth_status_failed", "error_type": type(exc).__name__}


def reader_configuration() -> dict[str, Any]:
    """Report routing, never credentials. Authentication does not prove tool support."""
    settings = read_json(Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json", {})
    settings = settings if isinstance(settings, dict) else {}
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    return {"configured_model": clean(os.environ.get("ANTHROPIC_MODEL") or env.get("ANTHROPIC_MODEL") or settings.get("model")),
            "configured_effort": clean(os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") or env.get("CLAUDE_CODE_EFFORT_LEVEL") or settings.get("effortLevel")),
            "provider_host": urlparse(os.environ.get("ANTHROPIC_BASE_URL") or env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").hostname or "",
            "api_retry_limit": DEFAULT_CLAUDE_API_RETRIES,
            "api_request_timeout_seconds": DEFAULT_CLAUDE_API_TIMEOUT_SECONDS,
            "retry_owner": "claude_cli",
            "capability_check": "authentication_only; per-paper results verify tool and structured-output support"}


def _failure_details(stdout: str, stderr: str = "") -> dict[str, Any]:
    payload = _cli_result(stdout)
    payload = payload if isinstance(payload, dict) else {}
    message = ""
    if payload.get("is_error") is True:
        errors = payload.get("errors") if isinstance(payload.get("errors"), list) else []
        message = "\n".join([clean(payload.get("result")), *(clean(error) for error in errors)])
    lowered = (message + "\n" + stderr).lower()
    if "requires responses" in lowered and "chat completions" in lowered:
        return {"failure_kind": "provider_protocol_mismatch", "status": "claude_unavailable", "retryable": False,
                "message": "Configured model requires Responses tool calls, but the selected provider account only supports Chat Completions. Repeating this paper cannot repair the provider route."}
    if any(token in lowered for token in ("not logged in", "unauthorized", "invalid api key", "credit balance")):
        return {"failure_kind": "provider_auth_or_balance", "status": "claude_unavailable", "retryable": False,
                "message": "Configured reading provider rejected authentication or lacks available balance."}
    if payload.get("is_error") is True:
        return {"failure_kind": "provider_error", "status": "failed", "retryable": True,
                "message": "Reader returned is_error=true; inspect the saved stdout for the provider response."}
    return {}


def _save_process_logs(paper_dir: Path, stdout: Any, stderr: Any) -> dict[str, str]:
    paths = {}
    for name, value in (("stdout", stdout), ("stderr", stderr)):
        path = paper_dir / ("claude_stdout.json" if name == "stdout" else "claude_stderr.log")
        if path.exists():
            index = 1
            while path.with_name(f"{path.stem}.{index}{path.suffix}").exists():
                index += 1
            archived = path.with_name(f"{path.stem}.{index}{path.suffix}")
            path.replace(archived)
            paths[f"previous_{name}_path"] = str(archived)
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")
        write_text(path, text)
        paths[f"{name}_path"] = str(path)
    return paths


def _save_reader_result(directory: Path, payload: dict[str, Any]) -> None:
    """Keep prior invocation costs/failures when a retry replaces current status."""
    path = directory / "claude_read_results.json"
    moved = {item[key]: item[f"previous_{key}"]
             for item in payload.get("items", [])
             for key in ("stdout_path", "stderr_path")
             if item.get(key) and item.get(f"previous_{key}")}
    # A partial-batch retry may rotate logs referenced by an older invocation,
    # not just the immediately preceding one. Preserve their actual targets.
    if moved:
        for previous in directory.glob("claude_read_results*.json"):
            recorded = read_json(previous, {})
            changed = False
            for item in recorded.get("items", []):
                for key in ("stdout_path", "stderr_path"):
                    if item.get(key) in moved:
                        item[key] = moved[item[key]]
                        changed = True
            if changed:
                write_json(previous, recorded)
    if path.is_file():
        index = 1
        archived = directory / f"claude_read_results.{index}.json"
        while archived.exists():
            index += 1
            archived = directory / f"claude_read_results.{index}.json"
        write_json(archived, read_json(path, {}))
        payload["previous_result_path"] = str(archived)
    write_json(path, payload)


def _queue_items(run_dir: Path, *, only_failed: bool) -> list[dict[str, Any]]:
    queue = read_json(run_dir / "reading_queue.json", {})
    if not isinstance(queue, dict) or queue.get("status") not in {"pending", "ready_for_validation"}:
        raise ValueError("reading_queue.json is missing; run prepare-reads first")
    items = [item for item in queue.get("pending") or [] if isinstance(item, dict)]
    if not only_failed or not items:
        return items
    execution = read_json(run_dir / "claude_read_results.json", {})
    attempts = [row for row in execution.get("items", []) if isinstance(row, dict)]
    if execution.get("status") == "claude_unavailable" or any(row.get("status") == "claude_unavailable" for row in attempts):
        raise ValueError("Reading provider is unavailable; use the authorized fallback, not a per-paper retry")
    failures = read_json(run_dir / "read_artifacts.json", {}).get("failures") or []
    attempted = {clean(row.get("identity")) for row in attempts if row.get("status") != "not_attempted"}
    attempted.update(clean(row.get("identity")) for row in failures if isinstance(row, dict))
    # Inspect current artifacts so a timeout can be repaired before validation,
    # while an already successful repair is not repeated due to stale failures.
    failed = {clean(row.get("identity")) for row in validate_reads(run_dir, persist=False)["failures"]}
    selected = [item for item in items if clean(item.get("identity")) in attempted & failed]
    if not selected and any(clean(item.get("identity")) not in attempted for item in items):
        raise ValueError("Pending papers have no recorded attempt; run claude-reads without --only-failed")
    return selected


def _repair_suffix(run_dir: Path, identity: str) -> str:
    failures = read_json(run_dir / "read_artifacts.json", {}).get("failures") or []
    failure = next((row for row in failures if isinstance(row, dict) and clean(row.get("identity")) == identity), {})
    errors = [clean(error) for error in failure.get("errors") or [] if clean(error)]
    if not errors:
        return ""
    listed = "\n".join(f"- {error}" for error in errors)
    return f"""

这是一次 Claude 修复调用。已有非空 read.md 时先读它，保留正确科学内容；没有时直接完成首次精读。若错误涉及全文检查，必须按 source.txt 补读或重读全文，不得只修改完成标记。修复下列错误并返回完整结构化结果；确定性路径与哈希由后端重新绑定：
{listed}
"""


def _reader_command(
    claude: str,
    item: dict[str, Any],
    paper_dir: Path,
    full_text_path: Path,
) -> list[str]:
    local_pdf_path = Path(clean(item.get("local_pdf_path"))).expanduser()
    readable_directories = {paper_dir, full_text_path.parent}
    if str(local_pdf_path) != "." and local_pdf_path.is_file():
        readable_directories.add(local_pdf_path.parent)
    rules = []
    for directory in sorted(readable_directories, key=str):
        path = directory.resolve().as_posix()
        path = re.sub(r"^([A-Za-z]):/", lambda match: f"/{match.group(1).lower()}/", path)
        rules.append(f"Read(/{path}/**)")  # Claude absolute patterns start with //.
    command = [
        claude,
        "-p",
        "--safe-mode",
        "--no-session-persistence",
        "--no-chrome",
        "--settings",
        json.dumps({"env": _READER_SERVICE_ENV}, separators=(",", ":")),
        "--permission-mode",
        "dontAsk",
        "--tools",
        "Read",
        "--allowedTools",
        ",".join(rules),
        "--json-schema",
        json.dumps(_READER_OUTPUT_SCHEMA, ensure_ascii=True, separators=(",", ":")),
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    for directory in sorted(readable_directories, key=str):
        if directory != paper_dir:
            command.extend(["--add-dir", str(directory)])
    return command


def _cli_events(value: str) -> list[dict[str, Any]]:
    """Accept legacy JSON and CLI NDJSON; never promote a partial tool message."""
    try:
        payload = json.loads(value)
        return [payload] if isinstance(payload, dict) else []
    except (ValueError, TypeError):
        events = []
        for line in str(value or "").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # timeout can end halfway through the last event
            if isinstance(event, dict):
                events.append(event)
        return events


def _cli_result(value: str) -> dict[str, Any]:
    events = _cli_events(value)
    for event in reversed(events):
        if event.get("type") == "result":
            return event
    if len(events) == 1 and not events[0].get("type"):
        return events[0]  # legacy non-streaming output
    return {}


def _trace_summary(value: str) -> dict[str, Any]:
    events = _cli_events(value)
    retries = [{key: event[key] for key in ("attempt", "max_retries", "retry_delay_ms", "error_status", "error") if key in event}
               for event in events if event.get("type") == "system" and event.get("subtype") == "api_retry"]
    calls = []
    errors = []
    pdf_pages = []
    for event in events:
        result = event.get("tool_use_result")
        if isinstance(result, dict) and result.get("type") == "parts":
            file = result.get("file") if isinstance(result.get("file"), dict) else {}
            first, count = result.get("firstPage"), file.get("count")
            if isinstance(first, int) and isinstance(count, int) and first > 0 and count > 0:
                pdf_pages.append({"file_path": file.get("filePath"), "first_page": first, "last_page": first + count - 1})
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                inputs = block.get("input") if isinstance(block.get("input"), dict) else {}
                calls.append({"name": block.get("name"), **{k: inputs[k] for k in ("file_path", "offset", "limit", "pages") if k in inputs}})
            if block.get("type") == "tool_result" and block.get("is_error"):
                errors.append({"tool_use_id": block.get("tool_use_id"), "message": clean(block.get("content"))[:600]})
    return {"event_count": len(events), "tool_call_count": len(calls), "last_tool_calls": calls[-5:],
            "tool_error_count": len(errors), "recent_tool_errors": errors[-3:],
            "api_retry_count": len(retries), "last_api_retry": retries[-1] if retries else None,
            "pdf_pages_returned": pdf_pages,
            "final_result_observed": bool(_cli_result(value)),
            "interpretation": "Observed tool activity, not proof of scientific understanding"}


def _reader_output(value: str) -> dict[str, Any]:
    payload = _cli_result(value)
    if isinstance(payload, dict) and payload.get("is_error") is True:
        raise ValueError("Claude returned is_error=true, not a successful read")
    structured = payload.get("structured_output") if isinstance(payload, dict) else None
    if not isinstance(structured, dict) and isinstance(payload, dict):
        result = payload.get("result")
        structured = json.loads(result) if isinstance(result, str) else None
    if (
        not isinstance(structured, dict)
        or not isinstance(structured.get("read_markdown"), str)
        or not structured.get("read_markdown", "").strip()
        or not isinstance(structured.get("receipt"), dict)
        or structured.get("receipt", {}).get("status") != "complete"
    ):
        raise ValueError("Claude did not return the required structured read output")
    return structured


def _reported_usage(value: str) -> dict[str, Any]:
    """Expose client telemetry without treating route labels or estimates as proof."""
    payload = _cli_result(value)
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    counts = {key: int(usage[key]) for key in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    ) if isinstance(usage.get(key), (int, float)) and not isinstance(usage[key], bool)
        and math.isfinite(usage[key]) and usage[key] >= 0}
    model_usage = payload.get("modelUsage") if isinstance(payload.get("modelUsage"), dict) else {}
    models = sorted({clean(row.get("canonicalModel") or name) for name, row in model_usage.items() if isinstance(row, dict)})
    bases = sorted({clean(row.get("costBasis") or "unknown") for row in model_usage.values() if isinstance(row, dict)})
    cost = payload.get("total_cost_usd")
    result = {"tokens": counts, "client_reported_models": models, "cost_basis": bases or ["unknown"],
              "billing_verified": False, "model_identity_verified": False,
              "token_accounting": "client-reported fields; cache fields may use provider-specific accounting"}
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
        result["client_reported_cost_usd"] = cost
    return result if counts or models or "client_reported_cost_usd" in result else {}


def _usage_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    reported = [row["reported_usage"] for row in results if isinstance(row.get("reported_usage"), dict) and row["reported_usage"]]
    tokens: dict[str, int] = {}
    for usage in reported:
        for key, count in usage.get("tokens", {}).items():
            tokens[key] = tokens.get(key, 0) + count
    costs = [row["client_reported_cost_usd"] for row in reported if "client_reported_cost_usd" in row]
    return {"reported_item_count": len(reported), "token_totals": tokens,
            "cost_reported_item_count": len(costs), "client_reported_cost_usd": sum(costs) if costs else None,
            "billing_verified": False, "model_identity_verified": False,
            "cost_basis": sorted({basis for row in reported for basis in row.get("cost_basis", ["unknown"])}),
            "client_reported_models": sorted({model for row in reported for model in row.get("client_reported_models", [])})}


def _reading_item(item: dict[str, Any]) -> dict[str, Any]:
    """Translate the queue shape to the existing acquired-content binding shape."""
    return {**item, "text_path": item["full_text_path"], "pdf_path": item.get("local_pdf_path", ""),
            "paper": {"title": item.get("title"), "abstract": item.get("source_abstract", ""),
                      "abstract_zh": item.get("fixed_abstract_zh", ""), "venue": item.get("source"),
                      "url": item.get("paper_url"), "pdf_url": item.get("pdf_url")}}


def _run_one(claude: str, item: dict[str, Any], timeout_sec: int, repair_suffix: str) -> dict[str, Any]:
    started = time.time()
    try:
        paper_dir = Path(clean(item.get("read_path"))).expanduser().parent
        paper_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = Path(clean(item.get("prompt_path"))).expanduser()
        full_text_path = Path(clean(item.get("full_text_path"))).expanduser()
        full_text = full_text_path.read_text(encoding="utf-8")
        binding_item = _reading_item(item)
        started_fingerprints = _fingerprints(binding_item)
        if any(item.get(key) != started_fingerprints[key]
               for key in ("full_text_sha256", "pdf_sha256") if key in item):
            return {"identity": item.get("identity"), "status": "failed", "failure_kind": "reading_input_changed", "retryable": False,
                    "message": "Full text or PDF changed since prepare-reads; reacquire/prepare before reading."}
        if item.get("local_pdf_path") and "pdf_sha256" not in item:
            return {"identity": item.get("identity"), "status": "failed", "failure_kind": "reading_input_changed", "retryable": False,
                    "message": "Reading queue lacks the PDF binding; rerun prepare-reads before reading."}
        reader_input = paper_dir / "source.txt"
        write_text(reader_input, full_text)
        # Read offsets count newline-delimited lines; PDF form-feed characters are
        # page breaks, not additional tool lines (str.splitlines treats them as such).
        input_lines = full_text.count("\n") + int(bool(full_text) and not full_text.endswith("\n"))
        prompt = _deep_read_prompt({**item, "reader_input_path": "source.txt", "full_text_chars": len(full_text), "full_text_lines": input_lines}) + repair_suffix
        write_text(prompt_path, prompt)
        command = _reader_command(claude, item, paper_dir, reader_input)
        environment = {
            key: value for key, value in os.environ.items()
            if key not in _READER_SECRET_ENV
        }
        temp_dir = paper_dir / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        environment.update({"TMPDIR": str(temp_dir), "TMP": str(temp_dir), "TEMP": str(temp_dir)})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"identity": item.get("identity"), "status": "failed",
                "failure_kind": "reading_input_unavailable", "retryable": False,
                "error_type": type(exc).__name__, "message": str(exc)[:500],
                "duration_seconds": round(time.time() - started, 3)}
    usage: dict[str, Any] = {}
    log_paths: dict[str, str] = {}
    try:
        process = subprocess.run(
            command,
            cwd=paper_dir,
            env=environment,
            input=prompt,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=max(60, int(timeout_sec)),
            check=False,
        )
        log_paths = _save_process_logs(paper_dir, process.stdout, process.stderr)
        usage = _reported_usage(process.stdout)
        receipt_path = Path(clean(item.get("receipt_path"))).expanduser()
        read_path = Path(clean(item.get("read_path"))).expanduser()
        failure = _failure_details(process.stdout, process.stderr)
        if process.returncode == 0 and not failure:
            output = _reader_output(process.stdout)
            if _fingerprints(binding_item) != started_fingerprints:
                raise ValueError("Reading input changed while the external reader was running")
            # The external process declares its reading; only this backend binds
            # the completed output to the bytes it was authorized to inspect.
            raw_receipt = output["receipt"]
            raw_audit = raw_receipt.get("deep_read_audit") if isinstance(raw_receipt.get("deep_read_audit"), dict) else {}
            for key in ("full_text_sha256", "pdf_sha256", "source_abstract_sha256", "read_sha256"):
                raw_audit.pop(key, None)
            raw_receipt["deep_read_audit"] = raw_audit
            write_text(read_path, output["read_markdown"].rstrip() + "\n")
            write_json(receipt_path, raw_receipt)
            _normalize_read_artifacts(read_path, receipt_path, binding_item)
        success = not failure and process.returncode == 0 and receipt_path.is_file() and read_path.is_file()
        return {
            "identity": item.get("identity"),
            "status": "complete" if success else "failed",
            **failure,
            "return_code": process.returncode,
            "duration_seconds": round(time.time() - started, 3),
            "read_path": str(read_path),
            "receipt_path": str(receipt_path),
            "reported_usage": usage,
            "trace": _trace_summary(process.stdout),
            **log_paths,
        }
    except subprocess.TimeoutExpired as exc:
        log_paths = _save_process_logs(paper_dir, exc.stdout, exc.stderr)
        return {
            "identity": item.get("identity"),
            "status": "timeout",
            "duration_seconds": round(time.time() - started, 3),
            "timeout_seconds": timeout_sec,
            "timeout_scope": "entire_paper_process",
            "message": "Local total reading deadline expired; this alone does not establish a network or provider failure.",
            "failure_kind": "reader_timeout", "retryable": True,
            "reported_usage": _reported_usage(exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout or ""),
            "trace": _trace_summary(exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout or ""),
            **log_paths,
        }
    except Exception as exc:
        return {
            "identity": item.get("identity"),
            "status": "failed",
            "error_type": type(exc).__name__,
            "message": str(exc)[:500],
            "duration_seconds": round(time.time() - started, 3),
            **log_paths,
            "reported_usage": usage,
        }


def run_claude_reads(run_dir: Path, *, timeout_sec: int = DEFAULT_CLAUDE_TIMEOUT_SECONDS, only_failed: bool = False, workers: int = DEFAULT_CLAUDE_WORKERS) -> dict[str, Any]:
    directory = require_run(run_dir)
    workflow = _reading_workflow(directory)
    if clean(workflow.get("reading_preference")).lower() != "external_claude":
        raise ValueError("Codex reads directly by default; external execution requires reading_preference=external_claude")
    if read_json(directory / "reading_mode.json", {}).get("mode") != "external_claude_per_paper":
        raise ValueError("Claude reads require prepare-reads to select external_claude_per_paper mode")
    items = _queue_items(directory, only_failed=only_failed)
    if not items:
        return {"schema_version": 1, "status": "complete", "requested_count": 0, "completed_count": 0, "worker_count": 0, "max_concurrency": MAX_CLAUDE_CONCURRENCY, "pipeline_refill": True, "items": [], "generated_at": now_iso()}
    availability = claude_status()
    claude = clean(availability.get("path"))
    if availability.get("available") is not True:
        payload = {
            "schema_version": 1,
            "status": "claude_unavailable",
            "fallback_required": True,
            "requested_count": len(items),
            "claude": availability,
            "message": "Claude CLI is unavailable; prepare Codex batches sized for available authorized agents.",
            "generated_at": now_iso(),
        }
        _save_reader_result(directory, payload)
        update_run(directory, stage="claude_unavailable", counts={"claude_reads_requested": len(items)})
        return payload
    # Keep a bounded pool: as soon as one Claude finishes, the executor starts
    # the next paper with a fresh Claude process until the queue is exhausted.
    worker_count = max(1, min(MAX_CLAUDE_CONCURRENCY, int(workers or MAX_CLAUDE_CONCURRENCY), len(items)))
    results = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        pending = iter(items)
        def submit(item):
            return pool.submit(_run_one, claude, item, timeout_sec, _repair_suffix(directory, clean(item.get("identity"))) if only_failed else "")
        futures = {submit(item) for item in [next(pending) for _ in range(worker_count)]}
        provider_failed = False
        while futures:
            done, futures = wait(futures, return_when=FIRST_COMPLETED)
            completed_batch = [future.result() for future in done]
            results.extend(completed_batch)
            provider_failed |= any(row.get("status") == "claude_unavailable" for row in completed_batch)
            if not provider_failed:
                for _ in done:
                    item = next(pending, None)
                    if item is not None:
                        futures.add(submit(item))
        if provider_failed:
            results.extend({"identity": item.get("identity"), "status": "not_attempted", "failure_kind": "provider_unavailable", "retryable": False} for item in pending)
    order = {clean(item.get("identity")): index for index, item in enumerate(items)}
    results.sort(key=lambda item: order.get(clean(item.get("identity")), len(order)))
    completed = sum(item.get("status") == "complete" for item in results)
    unavailable = any(item.get("status") == "claude_unavailable" for item in results)
    payload = {
        "schema_version": 1,
        "status": "claude_unavailable" if unavailable else "complete" if completed == len(items) else "complete_with_failures",
        "fallback_required": unavailable,
        "reader": "external_claude_cli",
        "reader_configuration": reader_configuration(),
        "paper_timeout_seconds": timeout_sec,
        "requested_count": len(items),
        "completed_count": completed,
        "failed_count": len(items) - completed,
        "worker_count": worker_count,
        "max_concurrency": MAX_CLAUDE_CONCURRENCY,
        "pipeline_refill": True,
        "pipeline_batch_count": (len(items) + worker_count - 1) // worker_count,
        "only_failed_repair": only_failed,
        "items": results,
        "usage_summary": _usage_summary(results),
        "generated_at": now_iso(),
    }
    _save_reader_result(directory, payload)
    update_run(directory, stage="claude_single_paper_reading", counts={"claude_reads_requested": len(items), "claude_reads_completed": completed, "claude_concurrency": worker_count})
    return payload
