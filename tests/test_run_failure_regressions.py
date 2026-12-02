"""Small fixtures reproducing failures from the October research runs."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import claude_reads as reader, fulltext, metadata, reading_artifacts, storage
from recommend_service.channels import europepmc, neurips


def response(value, url="https://example.org/data"):
    r = requests.Response()
    r.status_code = 200
    r.url = url
    r._content = (value if isinstance(value, str) else json.dumps(value)).encode()
    return r


PROTOCOL_ERROR = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                             "result": "API Error: 400 gpt-6.1-sol requires Responses for tool calls; this account only supports Chat Completions"})


class RunFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for context in (patch.object(storage, "WORK_ROOT", self.root), patch.object(europepmc, "METADATA_CACHE_ROOT", self.root / "cache")):
            context.start()
            self.addCleanup(context.stop)

    def test_error_envelope_is_not_success_and_protocol_is_not_a_paper_retry(self):
        failure = reader._failure_details(PROTOCOL_ERROR)
        self.assertEqual(failure["status"], "claude_unavailable")
        self.assertFalse(failure["retryable"])
        self.assertEqual(failure["failure_kind"], "provider_protocol_mismatch")
        with self.assertRaisesRegex(ValueError, "is_error"):
            reader._reader_output(PROTOCOL_ERROR)

    def test_timeout_keeps_partial_output_and_does_not_leave_old_stdout_as_current(self):
        paper = self.root / "papers/0001"
        paper.mkdir(parents=True)
        source = paper / "full.txt"
        source.write_text("paper body")
        old = paper / "claude_stdout.json"
        old.write_text(PROTOCOL_ERROR)
        item = {"identity": "test", "read_path": str(paper / "read.md"), "receipt_path": str(paper / "receipt.json"), "prompt_path": str(paper / "prompt.md"), "full_text_path": str(source)}
        with patch.object(reader.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 360, output=b'partial current output', stderr=b'current error')):
            result = reader._run_one("claude", item, 360, "")
        self.assertEqual(result["failure_kind"], "reader_timeout")
        self.assertEqual(Path(result["stdout_path"]).read_text(), "partial current output")
        self.assertEqual((paper / "claude_stdout.1.json").read_text(), PROTOCOL_ERROR)
        with patch.object(reader.subprocess, "run", return_value=Mock(returncode=0, stdout=PROTOCOL_ERROR, stderr="")):
            result = reader._run_one("claude", item, 360, "")
        self.assertEqual(result["status"], "claude_unavailable")
        self.assertFalse((paper / "read.md").exists())

    def test_one_provider_failure_stops_refill_and_allows_fallback_for_mixed_batch(self):
        run = self.root / "run"
        run.mkdir()
        plan = {"workflow": {"stop_after": "reading", "reading_preference": "external_claude"}}
        for name, value in {"run.json": {"run_id": "run"}, "plan.json": plan, "metadata.json": {"plan_fingerprint": storage.stable_hash(plan)}, "reading_mode.json": {"mode": "external_claude_per_paper"}}.items():
            storage.write_json(run / name, value)
        items = [{"identity": str(i)} for i in range(4)]
        def execute(_claude, item, *_args):
            return {"identity": item["identity"], "status": "complete"} if item["identity"] == "0" else {"identity": item["identity"], **reader._failure_details(PROTOCOL_ERROR)}
        with patch.object(reader, "claude_status", return_value={"available": True, "path": "claude"}), patch.object(reader, "reader_configuration", return_value={}), patch.object(reader, "_queue_items", return_value=items), patch.object(reader, "_run_one", side_effect=execute) as dispatch:
            result = reader.run_claude_reads(run, workers=1)
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(result["status"], "claude_unavailable")
        self.assertTrue(result["fallback_required"])
        self.assertEqual(result["completed_count"], 1)
        self.assertEqual([x["status"] for x in result["items"]], ["complete", "claude_unavailable", "not_attempted", "not_attempted"])

    def test_title_wrap_fix_preserves_author_and_wrong_title_rejection(self):
        paper = {"title": "Informing Acquisition Functions via Foundation Models for Molecular Discovery", "authors": ["Qi Chen", "Fabio Ramos", "Florian Shkurti"]}
        text = "Under review\nINFORMING ACQUISITION FUNCTIONS VIA FOUNDA-\nTION MODELS FOR MOLECULAR DISCOVERY\nQi Chen, Fabio Ramos & Florian Shkurti\nABSTRACT\nBody"
        self.assertTrue(fulltext._identity_ok(paper, text))
        self.assertFalse(fulltext._identity_ok({**paper, "title": "Unrelated protein folding architecture"}, text))
        self.assertFalse(fulltext._identity_ok({**paper, "authors": ["Different Scientist"]}, text))

    def test_moving_epmc_count_restarts_same_query_once(self):
        spec = {"query": "protein", "start_date": "2026-01-01", "end_date": "2026-10-01"}
        item = {"id": "1", "source": "MED", "title": "A protein research paper"}
        pages = [{"hitCount": 2, "nextCursorMark": "next", "resultList": {"result": [item]}},
                 {"hitCount": 3, "resultList": {"result": []}},
                 {"hitCount": 1, "resultList": {"result": [item]}}]
        with patch.object(europepmc, "get", side_effect=[response(p) for p in pages]) as get:
            rows, proof = europepmc.fetch_metadata(spec)
        self.assertEqual(len(rows), 1)
        self.assertEqual(proof["snapshot_restart"]["attempts"], 1)
        self.assertEqual(get.call_args_list[0].kwargs['params']['query'], get.call_args_list[2].kwargs['params']['query'])
        self.assertEqual(get.call_args_list[2].kwargs['params']['cursorMark'], '*')

    def test_moving_biorxiv_count_discards_staging_on_only_one_restart(self):
        with patch.object(metadata, "_fetch_biorxiv_range_once", side_effect=[RuntimeError("bioRxiv total changed during pagination"), ([], {})]) as crawl:
            _, proof = metadata._fetch_biorxiv_range("2026-10-01", "2026-10-01")
        self.assertFalse(crawl.call_args_list[1].kwargs['reuse_staging'])
        self.assertEqual(proof['snapshot_restart']['attempts'], 1)
        with patch.object(metadata, "_fetch_biorxiv_range_once", side_effect=RuntimeError("bioRxiv total changed during pagination")) as crawl:
            with self.assertRaises(RuntimeError):
                metadata._fetch_biorxiv_range("2026-10-01", "2026-10-01")
        self.assertEqual(crawl.call_count, 2)

    def test_indexed_biorxiv_preprint_resolves_to_exact_native_version(self):
        paper = {"channel": "europepmc", "venue": "bioRxiv", "identity": "doi:10.64898/example", "published": "2026-09-03", "title": "A useful protein study", "abstract": "An indexed abstract", "identifiers": {"doi": "10.64898/example"}, "metadata": {"is_preprint": True}}
        item = {"doi": "10.64898/example", "date": "2026-09-03", "title": paper['title'], "abstract": paper['abstract'], "version": "2", "authors": "Alice Smith"}
        with patch.object(europepmc, "get", return_value=response({"messages": [{"status": "ok"}], "collection": [item]})):
            native = europepmc.resolve_fulltext_paper(paper)
        self.assertEqual(native['channel'], 'biorxiv')
        self.assertEqual(native['identifiers']['biorxiv_version'], '2')
        self.assertEqual(metadata.paper_identity(native), paper['identity'])
        self.assertEqual(native['metadata']['resolved_from_index']['channel'], 'europepmc')
        with patch.object(europepmc, "get", return_value=response({"messages": [{"status": "ok"}], "collection": [{**item, "date": "2026-10-01"}]})):
            with self.assertRaisesRegex(RuntimeError, 'one native'):
                europepmc.resolve_fulltext_paper(paper)

    def test_batch_acquisition_dispatches_resolved_native_paper_before_cache_lookup(self):
        paper = {"channel": "europepmc", "venue": "bioRxiv", "identifiers": {"doi": "10.64898/example", "europepmc_id": "PPR/123"}, "metadata": {"is_preprint": True}}
        native = {"channel": "biorxiv", "venue": "bioRxiv", "identifiers": {"doi": "10.64898/example", "biorxiv_version": "1"}}
        channel = fulltext.channel_for_paper(paper)
        from dataclasses import replace
        resolved_channel = replace(channel, fulltext=replace(channel.fulltext, resolve_paper=lambda _paper: native))
        owner = fulltext.channel_for_paper
        run = self.root / "run"
        run.mkdir()
        storage.write_json(run / "run.json", {"run_id": "run"})
        def acquire(p, directory):
            self.assertEqual(p, native)
            return {"paper": p, "identity": metadata.paper_identity(p), "full_text_available": True, "status": "acquired"}
        with patch.object(fulltext, "channel_for_paper", side_effect=lambda p: resolved_channel if p.get('channel') == 'europepmc' else owner(p)), patch.object(fulltext, "cached", return_value=None) as lookup, patch.object(fulltext, "acquire", side_effect=acquire), patch.object(fulltext, "publish_cache", side_effect=lambda p, d, r: r):
            result = fulltext.acquire_many([paper], run, workers=1)
        self.assertEqual(lookup.call_args.args[0], native)
        self.assertEqual(result['full_text_ready_count'], 1)

    def test_neurips_schedule_duplicates_and_journal_presentations_are_counted(self):
        event = {"id": 1, "name": "Hyperagents", "eventtype": "Poster", "virtualsite_url": "/virtual/2026/poster/1", "sourceurl": "https://openreview.net/group?id=NeurIPS.cc/2026/Conference", "paper_url": "https://openreview.net/forum?id=Paper1", "decision": "Accept (poster)", "authors": [{"fullname": "Alice Smith"}]}
        journal = {**event, 'id': 2, 'name': 'journal-contact@example.org', 'virtualsite_url': '/virtual/2026/poster/2', 'sourceurl': 'journal-track/NeurIPS_2026-Posters_JMLR.xlsx'}
        payload = {'count': 3, 'next': None, 'results': [event, copy.deepcopy(event), journal]}
        with patch.object(neurips, 'response', return_value=response(payload)):
            rows, proof = neurips._official_poster_events(2026)
        self.assertEqual(len(rows), 1)
        self.assertEqual(proof['duplicate_presentation_count'], 1)
        self.assertEqual(proof['excluded_journal_presentation_count'], 1)
        conflict = copy.deepcopy(event)
        conflict['paper_url'] = 'https://openreview.net/forum?id=Other'
        with patch.object(neurips, 'response', return_value=response({**payload, 'results': [event, conflict, journal]})):
            with self.assertRaisesRegex(RuntimeError, 'identity conflicts'):
                neurips._official_poster_events(2026)

    def test_neurips_conflicting_authors_require_matching_official_detail(self):
        event = {"id": 1, "name": "A Protein Paper", "eventtype": "Poster", "virtualsite_url": "/virtual/2026/poster/1", "sourceurl": "https://openreview.net/group?id=NeurIPS.cc/2026/Conference", "paper_url": "https://openreview.net/forum?id=Paper1", "decision": "Accept (poster)", "authors": [{"fullname": "Alice Smith"}]}
        other = {**event, 'authors': [{'fullname': 'Bob Jones'}]}
        payload = {'count': 2, 'next': None, 'results': [event, other]}
        detail = '<script type="application/ld+json">' + json.dumps({'name': event['name'], 'author': [{'name': 'Bob Jones'}]}) + '</script>'
        with patch.object(neurips, 'response', side_effect=[response(payload), response(detail, 'https://neurips.cc/virtual/2026/poster/1')]):
            rows, proof = neurips._official_poster_events(2026)
        self.assertEqual(neurips._event_authors(rows[0]), ['Bob Jones'])
        self.assertEqual(proof['duplicate_author_resolutions'][0]['basis'], 'official_detail_jsonld_title_and_authors')


if __name__ == '__main__':
    unittest.main()
