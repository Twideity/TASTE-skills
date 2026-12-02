from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "recommend-papers" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from recommend_service import cli, metadata  # noqa: E402
from recommend_service.channels import arxiv, biorxiv  # noqa: E402


def _focused_plan(*, sources: list[dict], decisions: list[dict]) -> dict:
    return {
        "request_scope": {
            "user_specified_time": True,
            "user_specified_channels": True,
            "as_of_date": "2026-08-04",
        },
        "workflow": {
            "mode": "focused",
            "research_question": "Which papers match the requested topic?",
            "rationale": "Use only the explicitly selected source.",
            "stop_after": "metadata",
            "reading_preference": "auto",
        },
        "channel_decisions": decisions,
        "sources": sources,
        "cache_policy": "reuse",
    }


class ClaudeCliDefaultsTests(unittest.TestCase):
    def test_new_plans_default_to_direct_codex_without_no_claude_flags(self):
        plan = _focused_plan(sources=[{"type": "arxiv", "start_date": "2026-07-01", "end_date": "2026-07-31", "categories": ["cs.AI"]}], decisions=[{"channel": "arxiv", "decision": "include", "reason": "Question source"}])
        plan["workflow"].pop("reading_preference")
        workflow = metadata.validate_plan(plan)["workflow"]
        self.assertEqual(workflow["reading_preference"], "codex")
        self.assertNotIn("user_disabled_claude", workflow)

    def test_default_doctor_does_not_check_external_authentication(self):
        with patch.object(cli, "claude_status") as authenticate:
            result = cli.doctor()
        self.assertEqual(result["reading_default"], "codex")
        self.assertEqual(result["claude"]["status"], "not_checked")
        authenticate.assert_not_called()

    def test_direct_preparation_command_keeps_legacy_alias(self):
        for name in ("prepare-codex-reads", "prepare-fast-read-batches"):
            with self.subTest(command=name), patch.object(cli, "prepare_fast_batches", return_value={"status": "ready"}) as prepare:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main([name, "--run-dir", "/tmp/run"]), 0)
                self.assertIsNone(prepare.call_args.kwargs["batch_count"])

    def _run_cli(self, *extra: str) -> dict:
        with tempfile.TemporaryDirectory() as temporary:
            output = io.StringIO()

            def fake_run(_run_dir: Path, *, timeout_sec: int, only_failed: bool, workers: int) -> dict:
                return {
                    "status": "complete",
                    "timeout_seconds": timeout_sec,
                    "only_failed": only_failed,
                    "workers": workers,
                }

            with patch.object(cli, "run_claude_reads", side_effect=fake_run):
                with redirect_stdout(output):
                    exit_code = cli.main([
                        "claude-reads",
                        "--run-dir",
                        temporary,
                        *extra,
                    ])

        self.assertEqual(exit_code, 0)
        return json.loads(output.getvalue())

    def test_normal_codex_call_uses_900_second_total_timeout(self) -> None:
        result = self._run_cli()

        self.assertEqual(result["timeout_seconds"], 900)

    def test_explicit_timeout_override_remains_supported(self) -> None:
        result = self._run_cli("--timeout", "120")

        self.assertEqual(result["timeout_seconds"], 120)


class PlanDecisionConsistencyTests(unittest.TestCase):
    def test_selected_source_requires_an_include_decision(self) -> None:
        plan = _focused_plan(
            sources=[{
                "type": "arxiv",
                "start_date": "2026-07-01",
                "end_date": "2026-07-31",
                "categories": ["cs.AI"],
            }],
            decisions=[{
                "channel": "biorxiv",
                "decision": "exclude",
                "reason": "The request is limited to arXiv.",
            }],
        )

        with self.assertRaisesRegex(ValueError, "arxiv.*include"):
            metadata.validate_plan(plan)

    def test_included_registered_channel_requires_a_source(self) -> None:
        plan = _focused_plan(
            sources=[{
                "type": "arxiv",
                "start_date": "2026-07-01",
                "end_date": "2026-07-31",
                "categories": ["cs.AI"],
            }],
            decisions=[
                {
                    "channel": "arxiv",
                    "decision": "include",
                    "reason": "The requested preprint source.",
                },
                {
                    "channel": "biorxiv",
                    "decision": "include",
                    "reason": "This decision must have a matching source.",
                },
            ],
        )

        with self.assertRaisesRegex(ValueError, "biorxiv.*source"):
            metadata.validate_plan(plan)

    def test_registered_alias_matches_its_selected_source(self) -> None:
        plan = _focused_plan(
            sources=[{
                "type": "venue",
                "venue_id": "neurips",
                "years": [2025],
                "complete_catalog": True,
            }],
            decisions=[{
                "channel": "nips",
                "decision": "include",
                "reason": "NIPS is a registered alias for NeurIPS.",
            }],
        )

        validated = metadata.validate_plan(plan)

        self.assertEqual(validated["sources"][0]["venue_id"], "neurips")


class MetadataReuseAuditTests(unittest.TestCase):
    def _audit_missing_partitioned_cache(self, source: dict, channel_module) -> dict:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata.json").write_text(json.dumps({
                "source_receipts": [{
                    "source": source,
                    "effective_source": source,
                    "status": "complete",
                    "cache": {"status": "cache_hit", "details": {"status": "complete"}},
                }],
            }), encoding="utf-8")
            with patch.object(channel_module, "METADATA_CACHE_ROOT", root / "cache"):
                return cli._metadata_reuse_audit(root)

    def test_arxiv_reuse_revalidates_every_partition(self) -> None:
        result = self._audit_missing_partitioned_cache({
            "type": "arxiv",
            "start_date": "2026-07-01",
            "end_date": "2026-07-01",
            "categories": ["cs.AI"],
        }, arxiv)

        self.assertFalse(result["reusable"])
        self.assertEqual(result["sources"][0]["reason"], "metadata_partition_contract_mismatch")

    def test_biorxiv_reuse_revalidates_every_partition(self) -> None:
        result = self._audit_missing_partitioned_cache({
            "type": "biorxiv",
            "start_date": "2026-07-01",
            "end_date": "2026-07-01",
        }, biorxiv)

        self.assertFalse(result["reusable"])
        self.assertEqual(result["sources"][0]["reason"], "metadata_partition_contract_mismatch")

    def test_arxiv_reuse_rejects_partition_with_incomplete_paper_metadata(self) -> None:
        source = {
            "type": "arxiv",
            "start_date": "2026-07-01",
            "end_date": "2026-07-01",
            "categories": ["cs.AI"],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata.json").write_text(json.dumps({
                "source_receipts": [{
                    "source": source,
                    "effective_source": source,
                    "status": "complete",
                    "cache": {"status": "cache_hit", "details": {"status": "complete"}},
                }],
            }), encoding="utf-8")
            cache_path = root / "cache" / "arxiv" / "cs.AI" / "2026-07-01.json"
            cache_path.parent.mkdir(parents=True)
            cache_path.write_text(json.dumps({
                "schema_version": arxiv.METADATA_SCHEMA,
                "source": "arxiv",
                "category": "cs.AI",
                "date": "2026-07-01",
                "complete": True,
                "provisional": False,
                "exhausted": True,
                "truncated": False,
                "range_exhaustion_proof": "complete test range",
                "papers": [{
                    "published": "2026-07-01",
                    "categories": ["cs.AI"],
                    "identifiers": {"arxiv_versioned_id": "2607.00001v1"},
                }],
            }), encoding="utf-8")
            with patch.object(arxiv, "METADATA_CACHE_ROOT", root / "cache"):
                result = cli._metadata_reuse_audit(root)

        self.assertFalse(result["reusable"])
        self.assertEqual(result["sources"][0]["reason"], "metadata_partition_contract_mismatch")


if __name__ == "__main__":
    unittest.main()
