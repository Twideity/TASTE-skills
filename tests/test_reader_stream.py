"""Streaming output preserves diagnostics without accepting unfinished output."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service.claude_reads import _cli_result, _reader_output, _reported_usage, _trace_summary, _failure_details
from recommend_service import claude_reads, storage


def test_reader_retry_settings_are_scoped_and_preserve_provider_and_model(tmp_path):
    command = claude_reads._reader_command("claude", {}, tmp_path, tmp_path / "source.txt")
    settings = json.loads(command[command.index("--settings") + 1])
    assert settings == {"env": {"CLAUDE_CODE_MAX_RETRIES": "3", "API_TIMEOUT_MS": "300000"}}
    assert "--no-session-persistence" in command and "dontAsk" in command
    config = claude_reads.reader_configuration()
    assert config["retry_owner"] == "claude_cli" and config["api_retry_limit"] == 3


def test_partial_stream_is_not_a_completed_read():
    events = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "source.txt", "offset": 1, "limit": 500}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "is_error": True, "content": "PDF page limit exceeded"}]}},
    ]
    stream = "\n".join(json.dumps(x) for x in events) + '\n{"type":'
    summary = _trace_summary(stream)
    assert summary["tool_call_count"] == 1 and summary["tool_error_count"] == 1
    assert not summary["final_result_observed"] and not _reported_usage(stream)
    with pytest.raises(ValueError):
        _reader_output(stream)


def test_timeout_trace_retains_provider_retry_without_claiming_completion():
    stream = json.dumps({"type": "system", "subtype": "api_retry", "attempt": 1,
                         "error_status": 504, "error": "server_error", "session_id": "not-needed"})
    trace = _trace_summary(stream)
    assert trace["api_retry_count"] == 1 and trace["last_api_retry"]["error_status"] == 504
    assert "session_id" not in trace["last_api_retry"]
    assert not trace["final_result_observed"] and not trace["tool_error_count"]


def test_pdf_trace_uses_returned_pages_not_requested_range():
    events = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "paper.pdf", "pages": "1,3-4,6-9"}}]}},
        {"type": "user", "tool_use_result": {"type": "parts", "firstPage": 1, "file": {"filePath": "paper.pdf", "count": 4}}},
    ]
    trace = _trace_summary("\n".join(json.dumps(event) for event in events))
    assert trace["pdf_pages_returned"] == [{"file_path": "paper.pdf", "first_page": 1, "last_page": 4}]


def test_final_stream_result_has_same_contract_as_legacy_json():
    result = {"type": "result", "is_error": False,
              "structured_output": {"read_markdown": "A real note", "receipt": {"status": "complete"}},
              "usage": {"input_tokens": 13, "output_tokens": 7}, "total_cost_usd": 0.02}
    stream = json.dumps({"type": "system", "subtype": "init"}) + "\n" + json.dumps(result)
    assert _reader_output(stream) == result["structured_output"]
    assert _reported_usage(stream)["tokens"]["output_tokens"] == 7
    assert _cli_result(stream) == result


def test_streaming_provider_rejection_is_not_retried_as_paper_failure():
    stream = json.dumps({"type": "system"}) + "\n" + json.dumps({"type": "result", "is_error": True, "result": "Invalid API key"})
    failure = _failure_details(stream)
    assert failure["status"] == "claude_unavailable" and not failure["retryable"]


@pytest.mark.parametrize("message,kind", [
    ("Invalid API key", "provider_auth_or_balance"),
    ("This model requires Responses; account only supports Chat Completions", "provider_protocol_mismatch"),
])
def test_cli_errors_array_classifies_unavailable_provider(message, kind):
    stream = json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": [message]})
    failure = _failure_details(stream)
    assert failure["failure_kind"] == kind
    assert failure["status"] == "claude_unavailable" and not failure["retryable"]


def test_retry_preserves_previous_costs_and_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    prior = {"status": "complete_with_failures", "usage_summary": {"client_reported_cost_usd": 0.8}, "items": [{"identity": "a", "status": "timeout"}]}
    claude_reads._save_reader_result(tmp_path, prior)
    current = {"status": "complete", "items": [{"identity": "a", "status": "complete"}]}
    claude_reads._save_reader_result(tmp_path, current)
    assert storage.read_json(Path(current["previous_result_path"])) == prior
    assert storage.read_json(tmp_path / "claude_read_results.json")["status"] == "complete"


def test_partial_retry_keeps_archived_summaries_bound_to_original_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    paper = tmp_path / "papers/a"
    paper.mkdir(parents=True)
    first = claude_reads._save_process_logs(paper, "original failure", "old error")
    claude_reads._save_reader_result(tmp_path, {"items": [{"identity": "a", "status": "timeout", **first}]})
    claude_reads._save_reader_result(tmp_path, {"items": [{"identity": "b", "status": "complete"}]})
    retried = claude_reads._save_process_logs(paper, "new success", "")
    claude_reads._save_reader_result(tmp_path, {"items": [{"identity": "a", "status": "complete", **retried}]})
    original = storage.read_json(tmp_path / "claude_read_results.1.json")["items"][0]
    assert Path(original["stdout_path"]).read_text() == "original failure"
    assert Path(original["stderr_path"]).read_text() == "old error"
    assert Path(retried["stdout_path"]).read_text() == "new success"


def test_changed_pdf_is_rejected_before_starting_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    text_path, pdf_path = tmp_path / "source.txt", tmp_path / "paper.pdf"
    text_path.write_text("The original extracted text remains unchanged.")
    pdf_path.write_bytes(b"original PDF bytes")
    item = {"identity": "a", "full_text_path": str(text_path), "local_pdf_path": str(pdf_path),
            "read_path": str(tmp_path / "paper/read.md"), "prompt_path": str(tmp_path / "paper/prompt.md")}
    item.update(claude_reads._fingerprints(claude_reads._reading_item(item)))
    pdf_path.write_bytes(b"a different PDF")
    with patch.object(claude_reads.subprocess, "run") as invoke:
        result = claude_reads._run_one("claude", item, 360, "")
    assert result["failure_kind"] == "reading_input_changed" and not result["retryable"]
    invoke.assert_not_called()


def test_missing_input_records_failure_without_aborting_other_papers(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    plan = {"workflow": {"stop_after": "reading", "reading_preference": "external_claude"}}
    for name, value in {
        "run.json": {"run_id": "run"}, "plan.json": plan,
        "metadata.json": {"plan_fingerprint": storage.stable_hash(plan)},
        "reading_mode.json": {"mode": "external_claude_per_paper"},
    }.items():
        storage.write_json(run / name, value)
    missing = {"identity": "missing", "read_path": str(run / "paper/read.md"),
               "prompt_path": str(run / "paper/prompt.md"), "full_text_path": str(run / "deleted.txt")}
    storage.write_json(run / "reading_queue.json", {"status": "pending", "pending": [missing, {"identity": "ok"}]})
    original = claude_reads._run_one
    def read(claude, item, timeout, suffix):
        return original(claude, item, timeout, suffix) if item["identity"] == "missing" else {"identity": "ok", "status": "complete"}
    with patch.object(claude_reads, "claude_status", return_value={"available": True, "path": "claude"}), patch.object(claude_reads, "_run_one", side_effect=read):
        result = claude_reads.run_claude_reads(run, workers=2)
    assert result["completed_count"] == 1 and result["failed_count"] == 1
    assert result["items"][0]["failure_kind"] == "reading_input_unavailable"
    assert (run / "claude_read_results.json").is_file()
