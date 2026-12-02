from __future__ import annotations

import sys
import json
import tempfile
from contextlib import nullcontext
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import http, storage
from recommend_service.channels import aaai, neurips, runtime
from recommend_service.channels.runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError


def response(body, url, status=200):
    r = requests.Response()
    r.status_code, r.url = status, url
    r._content = body.encode()
    r.headers["Content-Type"] = "text/html"
    return r


class ExactConferenceYearTests(unittest.TestCase):
    def test_explicit_year_does_not_fall_back(self):
        fetch = Mock(side_effect=AuthoritativeEmptyCatalog("Not published for 2026"))
        with self.assertRaises(AuthoritativeEmptyCatalog):
            aaai.CHANNEL.fetch_metadata({"years": [2026]}, fetch_exact=fetch)
        self.assertEqual([call.args[0]["years"] for call in fetch.call_args_list], [[2026]])

    def test_latest_usable_year_can_fall_back_only_after_proven_absence(self):
        row = {"title": "An experimental evaluation of protein models", "authors": ["Alice Smith"], "abstract": "We evaluate protein models with a carefully controlled experimental design and report comparative results and limitations.", "year": 2025, "venue": "AAAI", "url": "https://ojs.aaai.org/example", "track": "Main", "metadata": {"track": "Main", "track_source": "official_section"}}
        fetch = Mock(side_effect=[AuthoritativeEmptyCatalog("No 2026 edition"), ([row], {"adapter": "aaai_ojs_v2"})])
        rows, receipt = aaai.CHANNEL.fetch_metadata({"years": [2026], "latest_usable_year": True}, fetch_exact=fetch)
        self.assertEqual(len(rows), 1)
        self.assertEqual(receipt["requested_years"], [2026])
        self.assertEqual(receipt["effective_years"], [2025])
        self.assertTrue(receipt["year_fallback"])

    def test_network_failure_is_not_permission_to_change_year(self):
        fetch = Mock(side_effect=RuntimeError("Network unavailable"))
        with self.assertRaisesRegex(RuntimeError, "Network"):
            aaai.CHANNEL.fetch_metadata({"years": [2026], "latest_usable_year": True}, fetch_exact=fetch)
        self.assertEqual(fetch.call_count, 1)


class AaaiAnnualCatalogTests(unittest.TestCase):
    annual = "https://aaai.org/proceeding/aaai-40-2026/"

    def test_declared_complete_annual_catalog_avoids_archive_pagination(self):
        body = '''<p>The proceedings have been published in 2 consecutive issues:</p>
        <a href="https://ojs.aaai.org/index.php/AAAI/issue/view/683">Vol 40 No. 1: AAAI-26 Technical Tracks 1</a>
        <a href="https://ojs.aaai.org/index.php/AAAI/issue/view/684">Vol 40 No. 2: AAAI-26 Technical Tracks 2</a>
        <a href="https://ojs.aaai.org/index.php/AAAI/issue/view/683#section">AAAI Technical Track</a>'''
        with patch.object(aaai, "response", return_value=response(body, self.annual)) as fetch:
            issues, receipts, count = aaai._issues(2026)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.args[0], self.annual)
        self.assertEqual(len(issues), 2)
        self.assertEqual(receipts[0]["declared_issue_count"], count)

    def test_partial_annual_catalog_cannot_become_complete_smaller_archive(self):
        body = '<p>published in 2 consecutive issues</p><a href="https://ojs.aaai.org/index.php/AAAI/issue/view/683">AAAI-26 Technical Tracks 1</a>'
        archive = '<div class="obj_issue_summary"><a class="title" href="/index.php/AAAI/issue/view/683">AAAI-26 Technical Tracks 1</a></div>'
        with patch.object(aaai, "response", side_effect=[response(body, self.annual), response(archive, "https://ojs.aaai.org/index.php/AAAI/issue/archive")]):
            with self.assertRaisesRegex(IncompleteCatalogError, "declares 2 issues"):
                aaai._issues(2026)

    def test_official_pdf_has_a_scoped_timeout_without_duplicate_redirect(self):
        candidates = aaai.CHANNEL.pdf_candidates({"pdf_url": "https://ojs.aaai.org/index.php/AAAI/article/download/36980/40942"})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["timeout_seconds"], 120)
        self.assertEqual(candidates[0]["kind"], "aaai_ojs_pdf")


class NeuripsVirtualCatalogTests(unittest.TestCase):
    @staticmethod
    def event(event_id, name, group="Conference", decision="Accept (poster)"):
        return {"id": event_id, "name": name, "authors": [{"fullname": "Alice Smith"}], "decision": decision, "eventtype": "Poster", "virtualsite_url": f"/virtual/2026/loc/sydney/poster/{event_id}", "sourceurl": f"https://openreview.net/group?id=NeurIPS.cc/2026/{group}", "paper_url": f"https://openreview.net/forum?id=Paper{event_id}"}

    def test_missing_proceedings_uses_same_year_complete_virtual_metadata(self):
        events = [self.event(1, "Protein Design With Reliable Experimental Evidence"), self.event(2, "A Protein Evaluation Dataset", "Evaluations_and_Datasets_Track", "Accept (spotlight)")]
        payload = {"count": 2, "next": None, "results": events}

        def fetch(url, **kwargs):
            if url.endswith(".json"):
                return response(json.dumps(payload), url)
            event = events[int(url.rstrip('/').rsplit('/', 1)[-1]) - 1]
            return response(f'<html><h2>{event["name"]}</h2><p>Alice Smith</p><a href="{event["paper_url"]}">OpenReview</a><h3>Abstract</h3><p>We introduce a protein model and evaluate its predictions with carefully controlled experiments and report the observed limitations.</p><div>Show more</div></html>', url)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.object(storage, "WORK_ROOT", root), patch.object(runtime, "DATA_ROOT", root), patch.object(neurips, "get", side_effect=lambda url, **kw: response("Not found", url, 404)), patch.object(neurips, "response", side_effect=fetch):
                rows, proof = neurips.CHANNEL.fetch_metadata({"type": "venue", "venue_id": "neurips", "years": [2026], "complete_catalog": True})
        self.assertEqual(proof["effective_years"], [2026])
        self.assertFalse(proof["year_fallback"])
        self.assertEqual(proof["corpus_kind"], "accepted_virtual_catalog")
        self.assertTrue(proof["complete_catalog"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["authors"], ["Alice Smith"])
        self.assertNotIn("Show more", rows[0]["abstract"])
        self.assertEqual(rows[1]["track"], "Evaluations and Datasets Track")
        self.assertEqual(rows[1]["presentation_type"], "spotlight")
        self.assertEqual(rows[0]["pdf_url"], "https://openreview.net/pdf?id=Paper1")

    def test_incomplete_event_feed_is_not_a_complete_catalog(self):
        payload = {"count": 2, "next": "/next", "results": [self.event(1, "A Valid Paper Title")]}
        with patch.object(neurips, "response", return_value=response(json.dumps(payload), "https://neurips.cc/data.json")):
            with self.assertRaisesRegex(IncompleteCatalogError, "paginated"):
                neurips._official_poster_events(2026)

    def test_virtual_detail_rejects_wrong_year_redirect(self):
        row = {"year": 2026, "url": "https://neurips.cc/virtual/2026/poster/1", "metadata": {"neurips_event_id": "1"}}
        with patch.object(neurips, "response", return_value=response("wrong", "https://neurips.cc/virtual/2025/poster/1")):
            with self.assertRaisesRegex(IncompleteCatalogError, "different event/year"):
                neurips._virtual_detail(row)

    def test_openreview_pdf_requires_exact_note_id(self):
        paper = {"identifiers": {"openreview_id": "PaperA"}, "pdf_url": "https://openreview.net/pdf?id=PaperA"}
        candidate = neurips.CHANNEL.pdf_candidates(paper)[0]
        self.assertEqual(candidate["kind"], "neurips_openreview_pdf")
        self.assertTrue(neurips.CHANNEL.validate_fulltext_identity(paper, "", {**candidate, "url": candidate["url"]}, True)[0])
        self.assertFalse(neurips.CHANNEL.validate_fulltext_identity(paper, "", {**candidate, "url": "https://openreview.net/pdf?id=Papera"}, True)[0])


class ResponseBodyBudgetTests(unittest.TestCase):
    def test_budget_expiration_discards_partial_body(self):
        r = Mock(status_code=200, cookies={})
        r.iter_content.return_value = iter([b"first", b"second"])
        with http.bounded_request_policy(max_attempts=1, max_wait_seconds=1, wall_timeout_seconds=30), patch.object(http, "request_slot", return_value=nullcontext()), patch.object(http, "_policy_remaining", side_effect=[20, 10, 0]), patch.object(http.requests, "get", return_value=r):
            with self.assertRaises(http.ServiceRequestDeferred):
                http.get("https://example.org/paper.pdf")
        r.close.assert_called_once()

    def test_complete_body_remains_available_after_stream_is_closed(self):
        r = response("", "https://example.org/paper.pdf")
        r.iter_content = Mock(return_value=iter([b"%PDF-", b"complete"]))
        r.close = Mock()
        with http.bounded_request_policy(max_attempts=1, max_wait_seconds=1, wall_timeout_seconds=30), patch.object(http, "request_slot", return_value=nullcontext()), patch.object(http, "_policy_remaining", return_value=20), patch.object(http, "_record_response"), patch.object(http.requests, "get", return_value=r) as fetch:
            result = http.get(r.url)
        self.assertTrue(fetch.call_args.kwargs["stream"])
        self.assertEqual(result.content, b"%PDF-complete")
        self.assertTrue(result._content_consumed)
        r.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
