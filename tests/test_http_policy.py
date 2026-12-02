"""Rate-limit regressions without generating traffic against public services."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from email.utils import formatdate
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import fulltext, http, storage


BIO = "https://www.biorxiv.org/content/example.full.pdf"


def response(url=BIO, status=200, headers=None):
    result = requests.Response()
    result.url, result.status_code = url, status
    result._content, result._content_consumed = b"complete body", True
    result.headers.update(headers or {})
    return result


class HTTPPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.clock = 10000.0
        for context in (
            patch.object(storage, "WORK_ROOT", self.root),
            patch.object(http, "HTTP_STATE_ROOT", self.root / "http"),
            patch.object(http.time, "time", side_effect=lambda: self.clock),
            patch.object(http.time, "monotonic", side_effect=lambda: self.clock),
            patch.object(http.time, "sleep", side_effect=self.advance),
        ):
            context.start()
            self.addCleanup(context.stop)

    def advance(self, seconds):
        self.clock += seconds

    def test_short_server_wait_is_not_inflated_and_expiry_allows_one_new_attempt(self):
        with patch.object(http.requests, "get", side_effect=[response(status=429, headers={"Retry-After": "3"}), response()]) as wire:
            first = http.get(BIO)
            self.assertEqual(http.receipt(first)["retry_history"][0]["retry_after_seconds"], 3)
            self.assertEqual(http.cooldown_remaining("biorxiv_web"), 3)
            with self.assertRaises(http.ServiceRequestDeferred):
                http.get(BIO)
            self.assertEqual(wire.call_count, 1)
            self.advance(3)
            self.assertEqual(http.get(BIO).status_code, 200)
            self.assertEqual(wire.call_count, 2)

    def test_429_backoff_survives_new_calls_and_resets_on_success_or_idle(self):
        with patch.object(http.requests, "get", side_effect=lambda *a, **k: response(status=429)):
            for delay in (5, 10, 20, 40, 60, 60):
                result = http.get(BIO)
                self.assertEqual(http.receipt(result)["retry_history"][0]["retry_after_seconds"], delay)
                self.assertEqual(http.cooldown_remaining("biorxiv_web"), delay)
                self.advance(delay)
        with patch.object(http.requests, "get", return_value=response()):
            http.get(BIO)
        self.assertEqual(http._throttle_delay("biorxiv_web", 0), 5)
        http._record_response("biorxiv_web", 429, 5)
        self.advance(601)
        self.assertEqual(http._throttle_delay("biorxiv_web", 0), 5)

    def test_retry_after_date_and_long_server_wait_are_preserved(self):
        for raw, expected in (("172800", 172800), (formatdate(self.clock + 12, usegmt=True), 12)):
            with self.subTest(value=raw):
                self.assertEqual(http._retry_after(response(headers={"Retry-After": raw}), 0), expected)

    def test_plain_403_does_not_pause_unrelated_urls_or_get_automatically_requeued(self):
        with patch.object(http.requests, "get", return_value=response(status=403)) as wire:
            result = http.get(BIO)
            self.assertEqual(wire.call_count, 1)
        self.assertEqual(http.cooldown_remaining("biorxiv_web"), 0)
        self.assertFalse(fulltext._transient_acquisition([http.receipt(result)])["retryable_after_cooldown"])

    def test_explicit_challenge_fails_promptly_without_retrying_the_batch(self):
        with patch.object(http.requests, "get", return_value=response(status=403, headers={"CF-Mitigated": "challenge"})) as wire:
            with self.assertRaisesRegex(http.ServiceRequestDeferred, "challenge verification") as raised:
                http.get(BIO)
            with self.assertRaisesRegex(http.ServiceRequestDeferred, "challenge verification"):
                http.get(BIO)
        self.assertEqual(wire.call_count, 1)
        self.assertEqual(self.clock, 10000)
        self.assertEqual(http.cooldown_remaining("biorxiv_web"), 900)
        self.assertFalse(fulltext._transient_acquisition([{"url": BIO, "error_type": "ServiceRequestDeferred", "message": str(raised.exception)}])["retryable_after_cooldown"])

    def test_permission_failure_does_not_suppress_an_independent_transient_route(self):
        result = fulltext._transient_acquisition([
            {"url": "https://europepmc.org/articles/example?pdf=render", "status_code": 403},
            {"url": BIO, "status_code": 429},
        ])
        self.assertTrue(result["retryable_after_cooldown"])
        self.assertEqual(result["cooldown_services"], ["biorxiv_web"])

    def test_unbounded_metadata_call_defers_long_cooldown_without_erasing_it(self):
        http._record_response("biorxiv", 429, 120)
        with patch.object(http.requests, "get") as wire:
            with self.assertRaisesRegex(http.ServiceRequestDeferred, "wait budget 30"):
                http.get("https://api.biorxiv.org/details/biorxiv/example")
        wire.assert_not_called()
        self.assertEqual(http.cooldown_remaining("biorxiv"), 120)
        self.assertEqual(self.clock, 10000)

    def test_spacing_and_cooldown_are_not_added_together(self):
        with http.request_slot("arxiv"):
            pass
        http._record_response("arxiv", 429, 5)
        with http.request_slot("arxiv"):
            self.assertEqual(self.clock, 10005)

    def test_sleeping_arxiv_retry_leaves_both_slots_free_to_inspect_retry_after(self):
        http._record_response("arxiv", 429, 35)

        def check_queued_caller(seconds):
            # Separate FileLock instances contend even within the same process.
            with http.FileLock(str(http._slot_path("arxiv", 0)), timeout=0):
                pass
            with self.assertRaisesRegex(http.ServiceRequestDeferred, r"http_429 .*35.0s remaining"):
                with http.request_slot("arxiv", max_wait_seconds=0):
                    self.fail("A queued caller must not start HTTP traffic during Retry-After")
            self.advance(seconds)

        with patch.object(http.time, "sleep", side_effect=check_queued_caller) as sleep:
            with http.request_slot("arxiv", max_wait_seconds=40):
                self.assertEqual(self.clock, 10035)
        sleep.assert_called_once_with(35)

    def test_outer_policy_cannot_raise_http_or_sdk_retry_cap(self):
        url = "https://api.crossref.org/works"
        for method in ("get", "post"):
            with self.subTest(method=method), http.bounded_request_policy(max_attempts=5, max_wait_seconds=30), patch.object(http, "request_slot", return_value=nullcontext()), patch.object(http.requests, method, side_effect=lambda *a, **k: response(url, 503)) as wire:
                self.assertEqual(getattr(http, method)(url).status_code, 503)
                self.assertEqual(wire.call_count, 3)
        callback = Mock(side_effect=requests.HTTPError(response=response(url, 429)))
        with http.bounded_request_policy(max_attempts=5, max_wait_seconds=30), patch.object(http, "request_slot", return_value=nullcontext()):
            with self.assertRaises(requests.HTTPError):
                http.service_call("crossref", callback, max_attempts=2)
        self.assertEqual(callback.call_count, 2)

    def test_single_connection_caps_survive_configuration_override(self):
        services = ("arxiv", "openreview", "biorxiv_web", "medrxiv_web", "crossref", "semantic_scholar")
        with patch.dict(os.environ, {"RECOMMEND_PAPERS_HTTP_CONCURRENCY": json.dumps(dict.fromkeys(services, 16))}):
            for service in services:
                self.assertEqual(http.concurrency_limit(service), 1)

    def test_redirect_observes_destination_cooldown_before_any_wire_request(self):
        http._record_response("biorxiv_web", 429, 5)
        origin = "https://doi.org/example"
        with patch.object(http.requests, "get", return_value=response(origin, 302, {"Location": BIO})) as wire:
            with self.assertRaises(http.ServiceRequestDeferred):
                http.get(origin)
        self.assertEqual(wire.call_count, 1)
        self.assertFalse(wire.call_args.kwargs["allow_redirects"])

    def test_redirect_does_not_forward_credentials_across_origin_or_scheme(self):
        origin = "https://example.org/start"
        for target in ("https://other.example/paper", "http://example.org/paper"):
            with self.subTest(target=target), patch.object(http.requests, "get", side_effect=[response(origin, 302, {"Location": target}), response(target)]) as wire:
                result = http.get(origin, headers={"Authorization": "secret", "Cookie": "session"})
                self.assertNotIn("Authorization", wire.call_args.kwargs["headers"])
                self.assertNotIn("Cookie", wire.call_args.kwargs["headers"])
                self.assertEqual(result.history[0].status_code, 302)

    def test_wait_reduces_wire_timeout_and_post_body_obeys_deadline(self):
        @contextmanager
        def delayed_slot(*a, **k):
            self.advance(8)
            yield

        for method in ("get", "post"):
            with self.subTest(method=method), http.bounded_request_policy(max_attempts=1, max_wait_seconds=10, wall_timeout_seconds=10), patch.object(http, "request_slot", side_effect=delayed_slot), patch.object(http.requests, method, return_value=response()) as wire:
                getattr(http, method)(BIO)
                self.assertEqual(wire.call_args.kwargs["timeout"], 2)
        r = response()
        r.iter_content = Mock(return_value=iter([b"first", b"second"]))
        r.close = Mock()
        with http.bounded_request_policy(max_attempts=1, max_wait_seconds=1), patch.object(http, "request_slot", return_value=nullcontext()), patch.object(http, "_policy_remaining", side_effect=[20, 10, 0]), patch.object(http.requests, "post", return_value=r):
            with self.assertRaisesRegex(http.ServiceRequestDeferred, "response body"):
                http.post(BIO)
        r.close.assert_called_once()

    def test_requeue_processes_ready_and_short_cooldown_before_long_cooldown(self):
        run = self.root / "run"
        storage.write_json(run / "run.json", {"run_id": "test"})
        papers = [{"channel": "biorxiv", "title": f"paper {i}", "identifiers": {"doi": f"10.64898/example{i}", "biorxiv_version": "1"}} for i in range(3)]
        calls, attempts = [], {}
        def acquire(paper, directory):
            index = papers.index(paper)
            calls.append(index)
            attempts[index] = attempts.get(index, 0) + 1
            success = attempts[index] > 1
            if success:
                self.assertEqual(http._request_policy.get()["max_attempts"], 1)
            return {"full_text_available": success, "status": "ready" if success else "temporarily_unavailable", "retryable_after_cooldown": not success, "cooldown_services": [str(index)]}
        def cooldown(service):
            return max(0, {"0": 10900, "1": 10005, "2": 10000}[service] - self.clock)
        with patch.dict(os.environ, {"RECOMMEND_PAPERS_COOLDOWN_REQUEUE_WAIT_CAP_SECONDS": "30"}), patch.object(fulltext, "cached", return_value=None), patch.object(fulltext, "acquire", side_effect=acquire), patch.object(fulltext, "publish_cache", side_effect=lambda p, d, r: r), patch.object(fulltext, "cooldown_remaining", side_effect=cooldown):
            result = fulltext.acquire_many(papers, run, workers=1)
        self.assertEqual(calls, [0, 1, 2, 2, 1])
        recovery = result["cooldown_requeue"]
        self.assertEqual(recovery["recovered_count"], 2)
        self.assertEqual(recovery["waited_seconds"], 5)
        self.assertEqual(recovery["skipped_indices"], [1])
        self.assertEqual(result["full_text_ready_count"], 2)

    def test_transient_server_and_truncated_body_are_not_absence(self):
        for failure in [
            {"url": BIO, "status_code": 503},
            {"url": BIO, "error_type": "ChunkedEncodingError"},
            {"url": BIO, "error_type": "IncompleteRead"},
        ]:
            result=fulltext._transient_acquisition([failure])
            self.assertTrue(result['retryable_after_cooldown'])
            self.assertEqual(result['failure_kind'],'transport_error')
            self.assertEqual(result['cooldown_services'],['biorxiv_web'])

    def test_ready_route_can_recover_same_paper_despite_another_long_cooldown(self):
        run=self.root/'run';storage.write_json(run/'run.json',{'run_id':'test'})
        paper={'channel':'biorxiv','title':'A paper','identifiers':{'doi':'10.64898/test','biorxiv_version':'1'}}
        results=[{'full_text_available':False,'status':'temporarily_unavailable','retryable_after_cooldown':True,'cooldown_services':['science_web','semantic_scholar']},
                 {'full_text_available':True,'status':'ready'}]
        with patch.object(fulltext,'cached',return_value=None), patch.object(fulltext,'acquire',side_effect=results) as acquire, patch.object(fulltext,'publish_cache',side_effect=lambda p,d,r:r), patch.object(fulltext,'cooldown_remaining',side_effect=lambda s:900 if s=='science_web' else 0):
            result=fulltext.acquire_many([paper],run,1)
        self.assertEqual(acquire.call_count,2)
        self.assertEqual(result['full_text_ready_count'],1)
        self.assertEqual(result['cooldown_requeue']['waited_seconds'],0)

    def test_receipts_redact_query_keys_and_exception_url_fragments(self):
        url='https://api.openalex.org/works?filter=doi%3A10.1234%2Fx&api_key=synthetic-secret'
        r=response(url=url)
        r._taste_retry_history=[{'message':f'Failure for {url}'}]
        result=http.receipt(r)
        self.assertNotIn('synthetic-secret',json.dumps(result))
        self.assertIn('filter=doi%3A10.1234%2Fx',result['url'])
        self.assertNotIn('synthetic-secret',http.redact_message("HTTPSConnectionPool url: /works?api_key=synthetic-secret"))
        self.assertEqual(http.redact_url(BIO+'?download=true'),BIO+'?download=true')


if __name__ == "__main__":
    unittest.main()
