from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import http, storage


URL = "https://www.biorxiv.org/content/10.64898/examplev1.full.pdf"


def response(url=URL, status=429, retry_after="0"):
    result = requests.Response()
    result.url, result.status_code = url, status
    result._content = b"Temporary response"
    result.headers.update({"Retry-After": retry_after, "Content-Type": "text/html", "Server": "cloudflare"})
    return result


def worker(root, barrier, output):
    storage.WORK_ROOT = Path(root).resolve()
    http.HTTP_STATE_ROOT = Path(root).resolve() / "http"
    http.MIN_INTERVALS["biorxiv_web"] = 0.04
    os.environ["RECOMMEND_PAPERS_HTTP_CONCURRENCY"] = '{"biorxiv_web": 32}'
    def wire(url, **kwargs):
        started = time.monotonic()
        time.sleep(0.08)
        output.put((started, time.monotonic(), kwargs["stream"]))
        return response(url, status=200)
    barrier.wait(timeout=10)
    with patch.object(http.requests, "get", side_effect=wire):
        http.get(URL, stream=True)


class BioRxivHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for context in (patch.object(storage, "WORK_ROOT", self.root), patch.object(http, "HTTP_STATE_ROOT", self.root / "http")):
            context.start()
            self.addCleanup(context.stop)

    def test_zero_or_past_retry_after_stops_after_one_attempt_and_blocks_html(self):
        for value in ("0", "Mon, 01 Jan 2001 00:00:00 GMT", ""):
            with self.subTest(retry_after=value):
                http._state_path("biorxiv_web").unlink(missing_ok=True)
                with patch.object(http.requests, "get", return_value=response(retry_after=value)) as wire:
                    result = http.get(URL)
                    self.assertEqual(result.status_code, 429)
                    self.assertEqual(wire.call_count, 1)
                    self.assertGreater(http.cooldown_remaining("biorxiv_web"), 4)
                    with self.assertRaisesRegex(http.ServiceRequestDeferred, "after HTTP 429"):
                        http.get("https://www.biorxiv.org/content/10.64898/examplev1")
                    self.assertEqual(wire.call_count, 1)
                proof = http.receipt(result)
                self.assertEqual(proof["retry_history"][0]["retry_after_seconds"], 5)
                self.assertEqual(proof["access_headers"]["Retry-After"], value)

    def test_longer_retry_after_and_post_also_respect_pause(self):
        with patch.object(http.requests, "post", return_value=response(retry_after="120")) as wire:
            result = http.post("https://www.biorxiv.org/example")
        self.assertEqual(wire.call_count, 1)
        self.assertGreater(http.cooldown_remaining("biorxiv_web"), 119)
        self.assertEqual(http.receipt(result)["retry_history"][0]["retry_after_seconds"], 120)

    def test_metadata_api_remains_independent_during_website_cooldown(self):
        self.assertEqual(http.service_for(URL), "biorxiv_web")
        self.assertEqual(http.service_for("https://api.biorxiv.org/details/biorxiv/example"), "biorxiv")
        self.assertEqual(http.service_for("https://www.medrxiv.org/content/example"), "medrxiv_web")
        with patch.object(http.requests, "get", return_value=response()):
            http.get(URL)
        api_url = "https://api.biorxiv.org/details/biorxiv/example"
        with patch.object(http.requests, "get", return_value=response(api_url, status=200)) as wire:
            self.assertEqual(http.get(api_url).status_code, 200)
        self.assertEqual(wire.call_count, 1)
        self.assertGreater(http.cooldown_remaining("biorxiv_web"), 4)
        self.assertEqual(http.cooldown_remaining("biorxiv"), 0)

    def test_cross_process_website_requests_are_serial_through_response_body(self):
        context = multiprocessing.get_context("spawn")
        barrier, output = context.Barrier(3), context.Queue()
        workers = [context.Process(target=worker, args=(str(self.root), barrier, output)) for _ in range(3)]
        for process in workers:
            process.start()
        try:
            intervals = sorted(output.get(timeout=12) for _ in workers)
            for process in workers:
                process.join(timeout=5)
                self.assertEqual(process.exitcode, 0)
            for previous, following in zip(intervals, intervals[1:]):
                self.assertGreaterEqual(following[0], previous[1])
                self.assertGreaterEqual(following[0] - previous[0], 0.035)
            self.assertTrue(all(stream is False for _, _, stream in intervals))
        finally:
            for process in workers:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=3)
            output.close()


if __name__ == "__main__":
    unittest.main()
