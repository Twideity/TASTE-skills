from __future__ import annotations

import io
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import http, storage


def response(url, body, status=200, content_type="application/json"):
    result = requests.Response()
    result.url, result.status_code = url, status
    result.headers["Content-Type"] = content_type
    result.raw = io.BytesIO(body.encode())
    return result


def process_worker(root, override, barrier, output):
    storage.WORK_ROOT = Path(root).resolve()
    http.HTTP_STATE_ROOT = Path(root).resolve() / "http"
    http.MIN_INTERVALS["openreview"] = 0.06
    os.environ["RECOMMEND_PAPERS_HTTP_CONCURRENCY"] = json.dumps({"openreview": override})
    barrier.wait(timeout=10)
    for _ in range(2):
        with http.request_slot("openreview"):
            start = time.monotonic()
            time.sleep(0.08)
            output.put((start, time.monotonic()))


class OpenReviewHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for context in (
            patch.object(storage, "WORK_ROOT", Path(self.tmp.name).resolve()),
            patch.object(http, "HTTP_STATE_ROOT", Path(self.tmp.name).resolve() / "http"),
            patch.dict(http.MIN_INTERVALS, openreview=0.06),
            patch.dict(os.environ, {"OPENREVIEW_USERNAME": "", "OPENREVIEW_PASSWORD": ""}),
        ):
            context.start()
            self.addCleanup(context.stop)

    def test_cross_process_limit_and_spacing_survive_different_overrides(self):
        context = multiprocessing.get_context("spawn")
        barrier, output = context.Barrier(3), context.Queue()
        workers = [context.Process(target=process_worker, args=(self.tmp.name, n, barrier, output)) for n in (1, 3, 99)]
        for worker in workers:
            worker.start()
        try:
            intervals = sorted(output.get(timeout=15) for _ in range(6))
            for worker in workers:
                worker.join(timeout=10)
                self.assertEqual(worker.exitcode, 0)
            for before, after in zip(intervals, intervals[1:]):
                self.assertGreaterEqual(after[0], before[1])
                self.assertGreaterEqual(after[0] - before[0], 0.055)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                worker.join(timeout=3)
            output.close()

    def test_sdk_login_and_each_read_share_direct_request_gate(self):
        starts, active, peak = [], 0, 0
        lock = threading.Lock()

        def wire(url, method="GET", **kwargs):
            nonlocal active, peak
            with lock:
                starts.append(time.monotonic())
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            body = '{"token":"test-token","user":{"profile":{"id":"~Test1"}}}' if method == "POST" else '{"notes":[],"count":0}'
            return response(url, body)

        settings = {"username": "test-user", "password": "test-password", "authenticated": True}
        with patch("recommend_service.credentials.openreview_settings", return_value=settings), patch.object(requests.adapters.HTTPAdapter, "send", side_effect=lambda request, **kw: wire(request.url, request.method, **kw)) as send, patch.object(http.requests, "get", side_effect=wire):
            for version in (1, 2):
                client = http.create_openreview_client(api_version=version)
                adapter = client.session.get_adapter(client.baseurl + "/notes")
                self.assertEqual(adapter.max_retries.total, 0)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(client.get_notes, limit=1) for _ in range(3)]
                    futures.append(pool.submit(http.get, "https://openreview.net/pdf?id=Test"))
                    for future in futures:
                        future.result(timeout=10)
            self.assertTrue(all(call.kwargs["timeout"] <= http.DEFAULT_TIMEOUT for call in send.call_args_list))
        self.assertEqual(peak, 1)
        self.assertEqual(len(starts), 10)
        self.assertTrue(all(b - a >= 0.055 for a, b in zip(starts, starts[1:])))

    def test_challenge_stops_following_process_routes_even_with_http_200(self):
        for status, url, body, content_type in (
            (403, "https://api2.openreview.net/notes", '{"name":"ChallengeRequiredError"}', "application/json"),
            (200, "https://openreview.net/challenge?redirect=/forum", '<h1>Verifying your browser</h1>', "text/html"),
        ):
            with self.subTest(status=status):
                http._state_path("openreview").unlink(missing_ok=True)
                r = response(url, body, status, content_type)
                r._content = body.encode()
                with patch.object(http.requests, "get", return_value=r) as fetch:
                    with self.assertRaisesRegex(http.ServiceRequestDeferred, "challenge verification"):
                        http.get(url)
                    with self.assertRaisesRegex(http.ServiceRequestDeferred, "challenge verification"):
                        http.get("https://openreview.net/pdf?id=Other")
                    callback = unittest.mock.Mock()
                    with self.assertRaises(http.ServiceRequestDeferred):
                        http.service_call("openreview", callback)
                    callback.assert_not_called()
                    self.assertEqual(fetch.call_count, 1)
                state = json.loads(http._state_path("openreview").read_text())
                self.assertEqual(state["reason"], "openreview_challenge")
                self.assertGreater(http.cooldown_remaining("openreview"), 890)

    def test_sdk_429_has_one_wire_attempt_and_shared_retry_after(self):
        settings = {"username": "", "password": "", "authenticated": False}
        r = response("https://api2.openreview.net/notes", '{"name":"RateLimitError"}', 429)
        r.headers["Retry-After"] = "120"
        with patch("recommend_service.credentials.openreview_settings", return_value=settings), patch.object(requests.adapters.HTTPAdapter, "send", return_value=r) as send:
            client = http.create_openreview_client()
            with self.assertRaises(http.ServiceRequestDeferred) as raised:
                client.get_notes(limit=1)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(raised.exception._taste_retry_history[0]["status_code"], 429)
            self.assertGreater(http.cooldown_remaining("openreview"), 110)

    def test_sdk_challenge_during_constructor_does_not_retry_login(self):
        settings = {"username": "test-user", "password": "test-password", "authenticated": True}
        r = response("https://api2.openreview.net/login", '{"name":"ChallengeRequiredError"}', 403)
        with patch("recommend_service.credentials.openreview_settings", return_value=settings), patch.object(requests.adapters.HTTPAdapter, "send", return_value=r) as send:
            for _ in range(2):
                with self.assertRaisesRegex(http.ServiceRequestDeferred, "challenge verification"):
                    http.create_openreview_client()
            self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
