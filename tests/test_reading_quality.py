"""Behavioral regressions for question-aware reading and honest artifact checks."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import claude_reads, reading_artifacts, storage
from test_reading_artifacts import _read_markdown


class ReadingQualityTests(unittest.TestCase):
    def test_total_deadline_retains_upstream_error_without_claiming_provider_unavailable(self):
        run, _ = self.make_pdf_run()
        reading_artifacts.prepare_reads(run)
        event = json.dumps({"type": "system", "subtype": "api_retry", "error_status": 504, "error": "server_error"})
        error = claude_reads.subprocess.TimeoutExpired(["claude"], 900, output=event)
        with patch.object(claude_reads, "claude_status", return_value={"available": True, "path": "claude"}), \
                patch.object(claude_reads.subprocess, "run", side_effect=error):
            result = claude_reads.run_claude_reads(run)
        item = result["items"][0]
        self.assertEqual(item["timeout_scope"], "entire_paper_process")
        self.assertEqual(item["timeout_seconds"], 900)
        self.assertEqual(item["trace"]["last_api_retry"]["error_status"], 504)
        self.assertFalse(result["fallback_required"])

    def test_missing_declared_pdf_cannot_be_prepared_as_text_only(self):
        run, item = self.make_pdf_run()
        Path(item["pdf_path"]).unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Acquired PDF is missing"):
            reading_artifacts.prepare_reads(run)
        self.assertFalse((run / "reading_queue.json").exists())

    def test_fully_reused_reading_does_not_require_reader_authentication(self):
        run, _ = self.make_pdf_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(queued)
        reading_artifacts.validate_reads(run)
        self.assertEqual(reading_artifacts.prepare_reads(run)["pending_count"], 0)
        with patch.object(claude_reads, "claude_status") as authenticate:
            result = claude_reads.run_claude_reads(run)
        self.assertEqual((result["status"], result["requested_count"]), ("complete", 0))
        authenticate.assert_not_called()

    def test_timeout_can_be_retried_before_first_validation(self):
        run, _ = self.make_pdf_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        with patch.object(claude_reads, "claude_status", return_value={"available": True, "path": "claude"}), \
                patch.object(claude_reads, "_run_one", return_value={"identity": queued["identity"], "status": "timeout", "retryable": True}):
            claude_reads.run_claude_reads(run)
        self.assertFalse((run / "read_artifacts.json").exists())
        with patch.object(claude_reads, "claude_status", return_value={"available": True, "path": "claude"}), \
                patch.object(claude_reads, "_run_one", return_value={"identity": queued["identity"], "status": "complete"}) as retry:
            result = claude_reads.run_claude_reads(run, only_failed=True)
        self.assertEqual(result["requested_count"], 1)
        self.assertEqual(retry.call_count, 1)

    def test_only_failed_ignores_stale_validation_after_successful_repair(self):
        run, _ = self.make_pdf_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        reading_artifacts.validate_reads(run)
        old_validation = (run / "read_artifacts.json").read_bytes()
        self.finish_reader(queued)
        storage.write_json(run / "claude_read_results.json", {"items": [{"identity": queued["identity"], "status": "complete"}]})
        with patch.object(claude_reads, "claude_status") as authenticate, patch.object(claude_reads, "_run_one") as retry:
            result = claude_reads.run_claude_reads(run, only_failed=True)
        self.assertEqual(result["requested_count"], 0)
        authenticate.assert_not_called()
        retry.assert_not_called()
        self.assertEqual((run / "read_artifacts.json").read_bytes(), old_validation)

    def test_only_failed_does_not_silently_skip_unattempted_papers(self):
        run, _ = self.make_pdf_run()
        reading_artifacts.prepare_reads(run)
        with patch.object(claude_reads, "claude_status") as authenticate:
            with self.assertRaisesRegex(ValueError, "no recorded attempt"):
                claude_reads.run_claude_reads(run, only_failed=True)
        authenticate.assert_not_called()

    def test_only_failed_does_not_repeat_known_provider_failure(self):
        run, _ = self.make_pdf_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        storage.write_json(run / "claude_read_results.json", {"status": "claude_unavailable", "items": [
            {"identity": queued["identity"], "status": "claude_unavailable", "failure_kind": "provider_protocol_mismatch", "retryable": False}]})
        with patch.object(claude_reads, "claude_status") as authenticate, patch.object(claude_reads, "_run_one") as retry:
            with self.assertRaisesRegex(ValueError, "provider is unavailable"):
                claude_reads.run_claude_reads(run, only_failed=True)
        authenticate.assert_not_called()
        retry.assert_not_called()

    def test_broken_json_formula_control_character_is_rejected(self):
        text = _read_markdown("A Test Paper").replace("$L=x$", "$L=\x0crac{x}{y}$")
        errors = reading_artifacts.validate_read(text, "A Test Paper")
        self.assertTrue(any("control characters" in error for error in errors))

    def test_conference_edition_year_is_not_an_index_publication_date(self):
        self.assertEqual(reading_artifacts._source_label({}, {"venue": "ICLR", "year": 2026}), "ICLR 2026")
        self.assertEqual(reading_artifacts._source_label({}, {"venue": "ICML", "published": "2026-07-15"}), "ICML 2026")
        journal = reading_artifacts._source_label({}, {"venue": "Science", "published": "2026-09-01"})
        self.assertIn("索引日期：2026-09-01", journal)
        self.assertIn("日期类型需与正文核对", journal)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for context in (patch.object(storage, "WORK_ROOT", self.root),
                        patch.object(reading_artifacts, "_read_cache", return_value=self.root / "read-cache")):
            context.start()
            self.addCleanup(context.stop)

    def make_run(self, name="run", question="What can this method actually predict?"):
        run = self.root / name
        run.mkdir()
        source = self.root / "source.txt"
        if not source.exists():
            source.write_text("Title\nMethods: 40 tested compounds, 28 hits.\nPublished September 12, 2026.\n", encoding="utf-8")
        paper = {"title": "A Test Paper", "venue": "Science", "published": "2026-09-01",
                 "abstract": "We report measured evidence with important limitations.",
                 "url": "https://example.org/paper", "pdf_url": "https://example.org/paper.pdf",
                 "metadata": {"publication_dates": [{"kind": "indexed_first_publication", "value": "2026-09-01", "precision": "day", "source": "index"}],
                              "author_affiliations": ["Example University"]}}
        item = {"index": 1, "identity": "doi:10.test/paper", "paper": paper,
                "full_text_available": True, "text_path": str(source), "pdf_path": "", "text_chars": len(source.read_text())}
        plan = {"workflow": {"stop_after": "reading", "reading_preference": "external_claude",
                             "research_question": question, "user_requirements": ["Explain standard terminology"],
                             "subquestions": ["What is the compute budget?"], "open_questions": ["Is this experimental evidence?"],
                             "output_audience": "general researchers"},
                "request_scope": {"as_of_date": "2026-11-16"}}
        shortlist = {"papers": [paper]}
        for filename, value in {
            "run.json": {"run_id": name}, "plan.json": plan,
            "metadata.json": {"plan_fingerprint": storage.stable_hash(plan), "metadata_fingerprint": "meta"},
            "shortlist.json": shortlist,
            "full_text_results.json": {"status": "complete", "items": [item], "metadata_fingerprint": "meta", "shortlist_fingerprint": storage.stable_hash(shortlist)},
        }.items():
            storage.write_json(run / filename, value)
        return run, item

    def finish_reader(self, queued, *, source_line=None):
        text = _read_markdown(queued["title"])
        if source_line:
            text = text.replace("- **来源：** arXiv 2026", source_line)
        audit = {"mode": "dedicated_claude_subagent", "subagent_used": True, "status": "complete",
                 "text_path": queued["full_text_path"], "evidence_chars": queued["full_text_chars"],
                 "article_markdown_path": queued["read_path"], "article_markdown_written": True,
                 "inspected_locations": ["Methods and published-date statement"]}
        payload = {"structured_output": {"read_markdown": text, "receipt": {
            "status": "complete", "paper_id": queued["identity"], "title": queued["title"], "source": queued["source"],
            "subagent_deep_read": True, "article_markdown_path": queued["read_path"], "deep_read_audit": audit}},
            "usage": {"input_tokens": 300, "output_tokens": 40, "cache_read_input_tokens": 100},
            "total_cost_usd": 0.25, "modelUsage": {"configured-model": {"canonicalModel": "reported-model", "costBasis": "unknown"}}}
        with patch.object(claude_reads.subprocess, "run", return_value=type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()):
            result = claude_reads._run_one("claude", queued, 360, "")
        self.assertEqual(result["status"], "complete", result)
        return result

    def make_pdf_run(self, name="run"):
        run, item = self.make_run(name)
        pdf = self.root / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4\nOffline fixture for byte identity only.\n")
        fulltext = storage.read_json(run / "full_text_results.json", {})
        fulltext["items"][0]["pdf_path"] = str(pdf)
        storage.write_json(run / "full_text_results.json", fulltext)
        return run, fulltext["items"][0]

    def make_legacy_cache(self):
        run, item = self.make_pdf_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        cache = self.root / "read-cache"
        manifest = storage.read_json(cache / "manifest.json", {})
        manifest["read_contract_version"] = 5
        manifest.pop("research_context", None)
        manifest.pop("source_evidence", None)
        storage.write_json(cache / "manifest.json", manifest)
        receipt = storage.read_json(cache / "read_receipt.json", {})
        for key in ("pdf_sha256", "research_context", "source_evidence", "reading_task", "coverage_basis"):
            receipt["deep_read_audit"].pop(key, None)
        storage.write_json(cache / "read_receipt.json", receipt)
        return {name: (cache / name).read_bytes() for name in ("read.md", "manifest.json", "read_receipt.json")}

    def test_exact_legacy_note_is_only_prior_evidence_until_new_reader_finishes(self):
        before = self.make_legacy_cache()
        run, _ = self.make_pdf_run("legacy-update")
        prepared = reading_artifacts.prepare_reads(run)
        self.assertEqual(prepared["restored_count"], 0)
        self.assertEqual(prepared["pending_count"], 1)
        q = prepared["pending"][0]
        self.assertEqual(q["reading_task"], "question_update")
        self.assertEqual(q["prior_note_contract_version"], 5)
        self.assertIn("legacy_note_requires_current_evidence_review", q["update_reasons"])
        self.assertTrue(Path(q["prior_read_path"]).is_file())
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "blocked")
        for name, contents in before.items():
            self.assertEqual((self.root / "read-cache" / name).read_bytes(), contents)
        self.finish_reader(q)
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        self.assertEqual(storage.read_json(self.root / "read-cache/manifest.json", {})["read_contract_version"], reading_artifacts.READ_CONTRACT_VERSION)

    def test_corrupted_or_mismatched_legacy_notes_are_not_used_as_prior(self):
        before = self.make_legacy_cache()
        cache = self.root / "read-cache"
        for index, damage in enumerate(("note_bytes", "manifest_pdf", "manifest_identity", "receipt_title", "receipt_text", "receipt_abstract")):
            with self.subTest(damage=damage):
                for name, contents in before.items():
                    (cache / name).write_bytes(contents)
                manifest = storage.read_json(cache / "manifest.json", {})
                receipt = storage.read_json(cache / "read_receipt.json", {})
                if damage == "note_bytes":
                    (cache / "read.md").write_text("Wrong paper content.\n")
                elif damage == "manifest_pdf":
                    manifest["pdf_sha256"] = "wrong-pdf"
                elif damage == "manifest_identity":
                    manifest["identity"] = "doi:10.test/another-paper"
                elif damage == "receipt_title":
                    receipt["title"] = "Another Study"
                elif damage == "receipt_text":
                    receipt["deep_read_audit"]["full_text_sha256"] = "wrong-text"
                else:
                    receipt["deep_read_audit"]["source_abstract_sha256"] = "wrong-abstract"
                storage.write_json(cache / "manifest.json", manifest)
                storage.write_json(cache / "read_receipt.json", receipt)
                run, _ = self.make_pdf_run(f"corrupted-{index}")
                prepared = reading_artifacts.prepare_reads(run)
                self.assertEqual(prepared["restored_count"], 0)
                self.assertEqual(prepared["pending"][0]["reading_task"], "full_read")
                self.assertEqual(prepared["pending"][0]["prior_read_path"], "")

    def test_question_and_dates_reach_reader_and_native_fallback(self):
        run, _ = self.make_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        prompt = Path(queued["prompt_path"]).read_text()
        for content in ("What can this method actually predict?", "What is the compute budget?", "2026-11-16", "Example University", "indexed_first_publication"):
            self.assertIn(content, prompt)
        storage.write_json(run / "claude_read_results.json", {"status": "claude_unavailable"})
        batches = reading_artifacts.prepare_fast_batches(run, batch_count=4)
        self.assertEqual(batches["batch_count"], 1)
        self.assertEqual(batches["batches"][0]["items"][0]["research_context"], queued["research_context"])

    def test_corrected_date_survives_binding_validation_and_cache(self):
        run, _ = self.make_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        corrected = "- **来源：** Science，2026-09-12 在线发表；索引日期与正文不同。"
        self.finish_reader(queued, source_line=corrected)
        receipt_path = Path(queued["receipt_path"])
        before = receipt_path.read_bytes()
        result = reading_artifacts.validate_reads(run)
        self.assertEqual(result["status"], "complete")
        self.assertFalse(result["scientific_claims_verified"])
        self.assertEqual(receipt_path.read_bytes(), before)
        self.assertIn(corrected, Path(queued["read_path"]).read_text())
        self.assertIn(corrected, (self.root / "read-cache/read.md").read_text())

    def test_same_question_reuses_notes_new_question_requests_targeted_update(self):
        run, _ = self.make_run()
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(queued)
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        same, _ = self.make_run("same-question")
        reuse = reading_artifacts.prepare_reads(same)
        self.assertEqual((reuse["restored_count"], reuse["pending_count"]), (1, 0))
        self.assertEqual(reading_artifacts.validate_reads(same)["status"], "complete")
        changed, _ = self.make_run("new-question", "How expensive is real deployment?")
        update = reading_artifacts.prepare_reads(changed)
        self.assertEqual(update["question_update_count"], 1)
        q = update["pending"][0]
        self.assertEqual(q["reading_task"], "question_update")
        self.assertTrue(Path(q["prior_read_path"]).is_file())
        self.assertIn("How expensive is real deployment?", Path(q["prompt_path"]).read_text())
        self.finish_reader(q)
        self.assertEqual(reading_artifacts.validate_reads(changed)["status"], "complete")

    def test_validation_rejects_changed_output_without_rebinding_receipt(self):
        run, _ = self.make_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        receipt = Path(q["receipt_path"])
        before = receipt.read_bytes()
        read = Path(q["read_path"])
        read.write_text(read.read_text().replace("实验显示性能提升。", "实验显示完全不同的结果。"))
        result = reading_artifacts.validate_reads(run)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("receipt read.md fingerprint mismatch", result["failures"][0]["errors"])
        self.assertEqual(receipt.read_bytes(), before)

    def test_validation_rejects_changed_source_and_reader_rejects_stale_queue(self):
        run, item = self.make_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        source = Path(item["text_path"])
        source.write_text(source.read_text() + "Changed evidence.\n")
        result = reading_artifacts.validate_reads(run)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("receipt full-text fingerprint mismatch", result["failures"][0]["errors"])
        with patch.object(claude_reads.subprocess, "run") as process:
            execution = claude_reads._run_one("claude", q, 360, "")
        self.assertEqual(execution["failure_kind"], "reading_input_changed")
        process.assert_not_called()

    def test_failed_question_update_cannot_validate_old_cached_note(self):
        run, _ = self.make_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        storage.write_json(run / "claude_read_results.json", {"items": [{"identity": q["identity"], "status": "failed", "message": "Update failed"}]})
        result = reading_artifacts.validate_reads(run)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failures"][0]["errors"], ["Update failed"])

    def test_valid_cache_restoration_supersedes_old_execution_failure(self):
        run, _ = self.make_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        storage.write_json(run / "claude_read_results.json", {"items": [{"identity": q["identity"], "status": "failed", "message": "Old timeout"}]})
        prepared = reading_artifacts.prepare_reads(run)
        self.assertEqual((prepared["restored_count"], prepared["pending_count"]), (1, 0))
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        # Restoring does not waive byte integrity checks.
        note = Path(q["read_path"])
        note.write_text(note.read_text() + "\n被修改的笔记。\n")
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "blocked")

    def test_new_source_status_for_same_question_requires_targeted_update(self):
        run, _ = self.make_run()
        q = reading_artifacts.prepare_reads(run)["pending"][0]
        self.finish_reader(q)
        self.assertEqual(reading_artifacts.validate_reads(run)["status"], "complete")
        changed, _ = self.make_run("new-source-status")
        fulltext = storage.read_json(changed / "full_text_results.json", {})
        paper = fulltext["items"][0]["paper"]
        paper["version"] = "corrected-2"
        paper["metadata"].update({
            "is_retracted": True,
            "corrections": {"notice": "https://publisher.example/correction"},
            "publication_status": "retracted",
            "related_versions": [{"identity": "doi:10.test/notice", "relationship": "retraction", "source": "https://index.example/notice"}],
            "identity_conflicts": [{"identity": "doi:10.test/conflict", "source": "https://index.example/conflict"}],
            "source_records": [{"channel": "publisher", "url": "https://publisher.example/paper", "metadata": {"is_retracted": False}}],
            "publication_dates": [{"kind": "published_online", "value": "2026-09-12", "precision": "day", "source": "https://publisher.example/paper"}],
        })
        storage.write_json(changed / "full_text_results.json", fulltext)
        prepared = reading_artifacts.prepare_reads(changed)
        update = prepared["pending"][0]
        self.assertEqual(update["update_reasons"], ["source_evidence_changed"])
        self.assertEqual(update["reading_task"], "question_update")
        self.assertTrue(Path(update["prior_read_path"]).is_file())
        prompt = Path(update["prompt_path"]).read_text()
        for content in ("is_retracted", "https://publisher.example/correction", "doi:10.test/notice", "doi:10.test/conflict", "2026-09-12", "corrected-2"):
            self.assertIn(content, prompt)
        # An old preserved note cannot be treated as having reviewed the notice.
        self.assertEqual(reading_artifacts.validate_reads(changed)["status"], "blocked")
        self.finish_reader(update)
        self.assertEqual(reading_artifacts.validate_reads(changed)["status"], "complete")
        storage.write_json(changed / "claude_read_results.json", {"status": "claude_unavailable"})
        native = reading_artifacts.prepare_fast_batches(changed, batch_count=1)
        self.assertTrue(native["batches"][0]["items"][0]["source_evidence"]["observations"]["is_retracted"])

    def test_source_evidence_ignores_citation_counts_and_retrieval_clock(self):
        paper = {"url": "https://example.org/paper", "metadata": {"is_retracted": False,
                 "cited_by_count": 1, "article_type_evidence": {"label": "research", "checked_at": "old"}}}
        updated = {**paper, "metadata": {**paper["metadata"], "cited_by_count": 99,
                   "article_type_evidence": {"label": "research", "checked_at": "new"}}}
        self.assertEqual(reading_artifacts._source_evidence(paper), reading_artifacts._source_evidence(updated))

    def test_usage_reports_unknown_billing_and_client_identity_honestly(self):
        run, _ = self.make_run()
        result = self.finish_reader(reading_artifacts.prepare_reads(run)["pending"][0])
        summary = claude_reads._usage_summary([result, {"status": "timeout"}])
        self.assertEqual(summary["token_totals"]["input_tokens"], 300)
        self.assertEqual(summary["client_reported_cost_usd"], 0.25)
        self.assertEqual(summary["cost_basis"], ["unknown"])
        self.assertEqual(summary["client_reported_models"], ["reported-model"])
        self.assertFalse(summary["billing_verified"])
        self.assertFalse(summary["model_identity_verified"])
        self.assertEqual(summary["reported_item_count"], 1)


if __name__ == "__main__":
    unittest.main()
