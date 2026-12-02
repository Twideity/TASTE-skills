from __future__ import annotations

import hashlib
import html
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import requests
from filelock import FileLock, Timeout

from .storage import HTTP_STATE_ROOT, now_iso, read_json, write_json


USER_AGENT = "TASTE-Recommend-Papers/1.0"
DEFAULT_TIMEOUT = 30
MIN_INTERVALS = {
    "arxiv": 3.1,
    "arxiv_pdf": 3.1,
    "biorxiv": 1.0,
    "biorxiv_web": 2.0,
    "nature_web": 1.0,
    "science_web": 1.0,
    "medrxiv_web": 2.0,
    "openreview": 2.0,
    "dblp": 1.0,
    "crossref": 1.0,
    "openalex": 1.0,
    "europepmc": 0.25,
    "unpaywall": 1.0,
    "acm": 0.5,
    "semantic_scholar": 1.0,
    # The anonymous OpenAIRE Search API is limited to 60 requests/hour.  ACM
    # enrichment batches many DOI values into one request, but keep starts
    # serialized and conservatively spaced as well.
    "openaire": 1.1,
    "hal": 0.5,
    "chatpaper": 10.1,
    "host-kdd.org": 20.1,
    "generic": 0.25,
}
DEFAULT_CONCURRENCY = {
    "arxiv": 1,
    "arxiv_pdf": 2,
    "biorxiv": 2,
    "biorxiv_web": 1,
    "nature_web": 1,
    "science_web": 1,
    "medrxiv_web": 1,
    # TASTE serializes official OpenReview client/API/PDF access through one
    # shared service gate, including SDK login and transport retries.
    "openreview": 1,
    # Latest TASTE serializes DBLP starts.  The public service is particularly
    # prone to 429s during complete multi-volume venue crawls.
    "dblp": 1,
    "crossref": 1,
    "openalex": 4,
    "europepmc": 4,
    "unpaywall": 2,
    "acm": 1,
    "semantic_scholar": 1,
    "openaire": 1,
    "hal": 3,
    "chatpaper": 1,
    "host-aclanthology.org": 6,
    "host-raw.githubusercontent.com": 4,
    "host-openaccess.thecvf.com": 6,
    "host-proceedings.neurips.cc": 4,
    "host-proceedings.mlr.press": 6,
    "host-ojs.aaai.org": 3,
    "host-www.ijcai.org": 4,
    "host-eccv.ecva.net": 4,
    "host-kdd.org": 1,
    "generic": 2,
}
_locks_guard = threading.Lock()
_semaphores: dict[tuple[str, int], threading.BoundedSemaphore] = {}
_request_policy: ContextVar[dict[str, float | int | None]] = ContextVar(
    "recommend_papers_request_policy",
    default={"max_attempts": None, "max_wait_seconds": None, "deadline": None},
)
_RXIV_WEB = {"biorxiv_web", "medrxiv_web"}


def redact_url(value: str) -> str:
    """Keep request provenance without persisting query credentials or userinfo."""
    parsed = urlparse(str(value or ""))
    if parsed.scheme not in {"http", "https"}:
        return str(value or "")
    secret_names = {"api_key", "apikey", "key", "token", "access_token", "auth", "authorization", "password", "secret", "signature", "sig"}
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if "@" not in parsed.netloc and not any(key.lower() in secret_names or key.lower().startswith("x-amz-") for key, _ in pairs):
        return str(value or "")
    query = [(key, "[REDACTED]" if key.lower() in secret_names or key.lower().startswith("x-amz-") else val) for key, val in pairs]
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunparse(parsed._replace(netloc=host, query=urlencode(query)))


def redact_message(value: Any) -> str:
    text = re.sub(r"https?://[^\s<>\"']+", lambda match: redact_url(match.group(0)), str(value))
    return re.sub(r"(?i)([?&](?:api_?key|key|(?:access_)?token|auth(?:orization)?|password|secret|sig(?:nature)?)=)[^&\s'\")]+", r"\1[REDACTED]", text)


def redact_receipt(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: redact_receipt(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_receipt(item) for item in value]
    return redact_message(value) if isinstance(value, str) else value


def service_for(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host == "export.arxiv.org":
        return "arxiv"
    if host == "arxiv.org" or host.endswith(".arxiv.org"):
        return "arxiv_pdf"
    if host in {"api.biorxiv.org", "api.medrxiv.org"}:
        return "biorxiv"
    if host == "biorxiv.org" or host.endswith(".biorxiv.org"):
        return "biorxiv_web"
    if host == "medrxiv.org" or host.endswith(".medrxiv.org"):
        return "medrxiv_web"
    if host == "nature.com" or host.endswith(".nature.com"):
        return "nature_web"
    if host == "science.org" or host.endswith(".science.org"):
        return "science_web"
    if "openreview.net" in host:
        return "openreview"
    if host in {"dblp.org", "www.dblp.org", "dblp.uni-trier.de", "dblp.dagstuhl.de"}:
        return "dblp"
    if "crossref.org" in host:
        return "crossref"
    if "openalex.org" in host:
        return "openalex"
    if "europepmc.org" in host:
        # A challenged website PDF must not put the independent EBI XML/search
        # API into cooldown; the API can still provide the same open article.
        return f"host-{host}"
    if "ebi.ac.uk" in host:
        return "europepmc"
    if "unpaywall.org" in host:
        return "unpaywall"
    if "dl.acm.org" in host:
        return "acm"
    if "semanticscholar.org" in host:
        return "semantic_scholar"
    if "openaire.eu" in host:
        return "openaire"
    if "archives-ouvertes.fr" in host:
        return "hal"
    if host == "chatpaper.com" or host.endswith(".chatpaper.com"):
        return "chatpaper"
    # Keep cooldowns and cross-process request slots isolated by host.  A 403
    # from one conference site must not stall every other official proceedings
    # host merely because both previously fell into a global "generic" bucket.
    normalized = re.sub(r"[^a-z0-9.-]+", "_", host.split(":", 1)[0])
    return f"host-{normalized}" if normalized else "generic"


def semantic_scholar_headers() -> dict[str, str]:
    key = (os.environ.get("SEMANTIC_SCHOLAR_API_KEY") or os.environ.get("S2_API_KEY") or "").strip()
    return {"x-api-key": key} if key else {}


def _service_family(service: str) -> str:
    return service.split("--", 1)[0]


def _effective_service(service: str) -> str:
    """Keep keyed OpenAlex traffic out of an exhausted anonymous quota state."""
    if service == "openalex":
        api_key = str(os.environ.get("OPENALEX_API_KEY") or "").strip()
        if api_key:
            digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
            return f"openalex--key-{digest}"
    if service == "openaire":
        token = str(os.environ.get("OPENAIRE_ACCESS_TOKEN") or "").strip()
        if token:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
            return f"openaire--token-{digest}"
    return service


def _state_path(service: str) -> Path:
    clean = re.sub(r"[^a-z0-9_.-]+", "_", service.lower()) or "generic"
    return HTTP_STATE_ROOT / f"{clean}.json"


def _lock_key(service: str) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "_", service.lower()) or "generic"


def _state_lock_path(service: str) -> Path:
    return HTTP_STATE_ROOT / f".{_lock_key(service)}.state.lock"


def _slot_path(service: str, index: int) -> Path:
    return HTTP_STATE_ROOT / f".{_lock_key(service)}.slot-{index:02d}.lock"


class ServiceRequestDeferred(RuntimeError):
    """A channel is cooling down longer than an interactive run should wait."""


_DBLP_HOSTS = ("dblp.org", "dblp.uni-trier.de", "dblp.dagstuhl.de")


def _dblp_url_candidates(url: str) -> list[str]:
    """Return equivalent official DBLP mirrors, preserving path/query exactly."""
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if host == "www.dblp.org":
        host = "dblp.org"
    if host not in _DBLP_HOSTS:
        return [url]
    hosts = [host, *[candidate for candidate in _DBLP_HOSTS if candidate != host]]
    return [parsed._replace(scheme="https", netloc=candidate).geturl() for candidate in hosts]


def _positive_float_env(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def concurrency_limit(service: str) -> int:
    """Return the independent request capacity for one API or official host.

    Operators may override defaults with a JSON object in
    RECOMMEND_PAPERS_HTTP_CONCURRENCY, for example
    {"host-aclanthology.org": 8, "default_host": 4}. Sensitive services and
    APIs with a single-connection policy stay at one.
    """
    configured: dict[str, Any] = {}
    raw = str(os.environ.get("RECOMMEND_PAPERS_HTTP_CONCURRENCY") or "").strip()
    if raw:
        try:
            payload = json.loads(raw)
            configured = payload if isinstance(payload, dict) else {}
        except (TypeError, ValueError):
            configured = {}
    family = _service_family(service)
    fallback = configured.get("default_host") if family.startswith("host-") else configured.get("generic")
    value = configured.get(service, configured.get(family, DEFAULT_CONCURRENCY.get(family, fallback if fallback is not None else DEFAULT_CONCURRENCY["generic"])))
    try:
        ceiling = 1 if family in {"openreview", "arxiv", "crossref", "semantic_scholar", "nature_web", "science_web"} | _RXIV_WEB else 32
        return max(1, min(ceiling, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_CONCURRENCY.get(family, DEFAULT_CONCURRENCY["generic"])


def _mutate_state(service: str, callback: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    path = _state_path(service)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(_state_lock_path(service))):
        state = read_json(path, {})
        if not isinstance(state, dict):
            state = {}
        callback(state)
        state["updated_at"] = now_iso()
        write_json(path, state)
        return state


@contextmanager
def _cross_process_slot(service: str, limit: int, *, max_wait_seconds: float | None = None) -> Iterator[None]:
    HTTP_STATE_ROOT.mkdir(parents=True, exist_ok=True)
    selected: FileLock | None = None
    started = time.monotonic()
    while selected is None:
        for index in range(limit):
            candidate = FileLock(str(_slot_path(service, index)))
            try:
                candidate.acquire(timeout=0)
                selected = candidate
                break
            except Timeout:
                continue
        if selected is None:
            if max_wait_seconds is not None and time.monotonic() - started >= max_wait_seconds:
                raise ServiceRequestDeferred(
                    f"{service} request deferred while waiting for a cross-process slot ({max_wait_seconds:.1f}s budget exhausted)"
                )
            remaining = None if max_wait_seconds is None else max(0.0, max_wait_seconds - (time.monotonic() - started))
            time.sleep(min(0.05, remaining) if remaining is not None else 0.05)
    try:
        yield
    finally:
        selected.release()


def cooldown_remaining(service: str) -> float:
    service = _effective_service(service)
    state = read_json(_state_path(service), {})
    if not isinstance(state, dict):
        return 0.0
    remaining = float(state.get("cooldown_until") or 0) - time.time()
    if remaining <= 0 and any(key in state for key in ("cooldown_until", "reason", "retry_attempt")):
        def clear_expired(current: dict[str, Any]) -> None:
            if float(current.get("cooldown_until") or 0) <= time.time():
                for key in ("cooldown_until", "reason", "retry_attempt"):
                    current.pop(key, None)

        current = _mutate_state(service, clear_expired)
        remaining = float(current.get("cooldown_until") or 0) - time.time()
        state = current
    hourly_remaining = 0.0
    if service == "openaire":
        now = time.time()
        timestamps = sorted(
            float(value) for value in (state.get("request_timestamps") or [])
            if now - float(value) < 3600.0
        )
        if len(timestamps) >= 60:
            hourly_remaining = max(0.0, timestamps[0] + 3600.0 - now)
    return max(0.0, remaining, hourly_remaining)


def _minimum_optional(current: float | int | None, requested: float | int) -> float | int:
    return requested if current is None else min(current, requested)


def _policy_remaining(policy: dict[str, float | int | None]) -> float | None:
    deadline = policy.get("deadline")
    return None if deadline is None else max(0.0, float(deadline) - time.monotonic())


@contextmanager
def bounded_request_policy(*, max_attempts: int, max_wait_seconds: float, wall_timeout_seconds: float = 30.0) -> Iterator[None]:
    """Bound retries, cooldown waits, and total time for optional fallbacks."""
    current = _request_policy.get()
    requested_deadline = time.monotonic() + max(0.1, float(wall_timeout_seconds))
    token = _request_policy.set({
        "max_attempts": int(_minimum_optional(current.get("max_attempts"), max(1, int(max_attempts)))),
        "max_wait_seconds": float(_minimum_optional(current.get("max_wait_seconds"), max(0.0, float(max_wait_seconds)))),
        "deadline": float(_minimum_optional(current.get("deadline"), requested_deadline)),
    })
    try:
        yield
    finally:
        _request_policy.reset(token)


def arxiv_page_policy():
    # Leave room for other readers to take their turns at the shared arXiv request interval.
    return bounded_request_policy(max_attempts=2, max_wait_seconds=45, wall_timeout_seconds=90)


@contextmanager
def request_slot(service: str, *, max_wait_seconds: float | None = None) -> Iterator[None]:
    # Metadata callers without an outer policy must also yield on long quotas,
    # rather than block a source for hours. This does not shorten the cooldown.
    max_wait_seconds = 30.0 if max_wait_seconds is None else max_wait_seconds
    service = _effective_service(service)
    family = _service_family(service)
    limit = concurrency_limit(service)
    with _locks_guard:
        semaphore = _semaphores.setdefault((service, limit), threading.BoundedSemaphore(limit))
    deadline = time.monotonic() + max_wait_seconds
    service_cap = (
        _positive_float_env("DBLP_MAX_RETRY_AFTER_WAIT_SEC", 10.0) if family == "dblp"
        else _positive_float_env("ACM_MAX_COOLDOWN_WAIT_SEC", 5.0) if family == "acm"
        else 30.0 if family == "openreview"
        else max_wait_seconds
    )

    def remaining_budget() -> float:
        return max(0.0, deadline - time.monotonic())

    wait = 0.0

    def reserve(state: dict[str, Any]) -> None:
        nonlocal wait
        now = time.time()
        if float(state.get("cooldown_until") or 0) <= now:
            for key in ("cooldown_until", "reason", "retry_attempt"):
                state.pop(key, None)
        cooldown_wait = max(0.0, float(state.get("cooldown_until") or 0) - now)
        if cooldown_wait and state.get("reason") in {"openreview_challenge", "access_challenge"}:
            raise ServiceRequestDeferred(
                f"{service} request deferred: challenge verification required; shared cooldown {cooldown_wait:.1f}s remaining"
            )
        if family in _RXIV_WEB and cooldown_wait and state.get("reason") == "http_429":
            raise ServiceRequestDeferred(
                f"{service} request deferred after HTTP 429; shared cooldown {cooldown_wait:.1f}s remaining"
            )
        spacing_wait = max(
            0.0,
            MIN_INTERVALS.get(family, MIN_INTERVALS["generic"])
            - (now - float(state.get("last_request_at") or 0)),
        )
        hourly_wait = 0.0
        if service == "openaire":
            timestamps = [
                float(value) for value in (state.get("request_timestamps") or [])
                if now - float(value) < 3600.0
            ]
            state["request_timestamps"] = timestamps
            if len(timestamps) >= 60:
                hourly_wait = max(0.0, timestamps[0] + 3600.0 - now)
        wait = max(cooldown_wait, spacing_wait, hourly_wait)
        if wait <= 0:
            state["last_request_at"] = now
            if service == "openaire":
                state.setdefault("request_timestamps", []).append(now)

    while True:
        if not semaphore.acquire(timeout=remaining_budget()):
            raise ServiceRequestDeferred(
                f"{service} request deferred while waiting for a thread slot ({max_wait_seconds:.1f}s budget exhausted)"
            )
        try:
            with _cross_process_slot(service, limit, max_wait_seconds=remaining_budget()):
                state = _mutate_state(service, reserve)
                if wait <= 0:
                    yield
                    return
        finally:
            semaphore.release()

        # A waiting process has no live HTTP request. Let other callers inspect
        # the shared cooldown, then compete for and recheck the next start.
        effective_cap = min(remaining_budget(), service_cap)
        if wait > effective_cap:
            reason = state.get("reason") or "request spacing or quota"
            raise ServiceRequestDeferred(
                f"{service} request deferred for persisted cooldown/spacing: {reason} "
                f"({wait:.1f}s remaining; wait budget {effective_cap:.1f}s)"
            )
        time.sleep(min(wait, 60.0))


def _record_response(service: str, status_code: int, retry_after: float = 0.0, retry_attempt: int = 0, *, reason: str = "") -> None:
    def update(state: dict[str, Any]) -> None:
        now = time.time()
        if status_code in {408, 429, 500, 502, 503, 504}:
            state["cooldown_until"] = max(float(state.get("cooldown_until") or 0), now + retry_after)
            state["reason"] = f"http_{status_code}"
            state["retry_attempt"] = retry_attempt
            if status_code == 429:
                previous = int(state.get("consecutive_429") or 0) if now - float(state.get("last_429_at") or 0) < 600 else 0
                state["consecutive_429"] = min(previous + 1, 5)
                state["last_429_at"] = now
        elif status_code == 403 and retry_after > 0:
            state["cooldown_until"] = max(float(state.get("cooldown_until") or 0), now + retry_after)
            state["reason"] = reason or "http_403"
        elif float(state.get("cooldown_until") or 0) <= now:
            for key in ("cooldown_until", "reason", "retry_attempt"):
                state.pop(key, None)
            if 200 <= status_code < 400:
                state.pop("consecutive_429", None)
                state.pop("last_429_at", None)

    _mutate_state(service, update)


def _retry_after(response: requests.Response, fallback: float = 120.0) -> float:
    raw = str(response.headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return float(raw)
    if raw:
        try:
            return max(0.0, parsedate_to_datetime(raw).timestamp() - time.time())
        except Exception:
            pass
    return fallback


def _throttle_delay(service: str, server_delay: float) -> float:
    """Honor positive server waits; only missing/zero hints use local backoff."""
    if server_delay > 0:
        return server_delay
    state = read_json(_state_path(_effective_service(service)), {})
    count = int(state.get("consecutive_429") or 0) if time.time() - float(state.get("last_429_at") or 0) < 600 else 0
    return min(60.0, 5.0 * (2 ** min(count, 4)))


def _response_delay(service: str, response: requests.Response, attempt: int) -> float:
    if response.status_code == 429:
        return _throttle_delay(service, _retry_after(response, 0.0))
    return _retry_after(response, 0.0) or min(30.0, 2.0 ** attempt)


def _check_access_challenge(service: str, response: requests.Response) -> None:
    is_openreview = _service_family(service) == "openreview"
    challenged = (is_openreview and urlparse(response.url or "").path.rstrip("/") == "/challenge") or response.headers.get("CF-Mitigated", "").lower() == "challenge"
    content_type = response.headers.get("Content-Type", "").lower()
    if _service_family(service) == "dblp" and response.status_code in {200, 202} and "html" in content_type:
        challenged |= "making sure you're not a bot" in html.unescape(response.text[:16384]).lower()
    if is_openreview and "json" in content_type and response.status_code == 403:
        try:
            challenged |= response.json().get("name") == "ChallengeRequiredError"
        except (ValueError, AttributeError):
            pass
    elif is_openreview and "html" in content_type:
        challenged |= "verifying your browser" in response.text[:16384].lower()
    if challenged:
        # A browser challenge is not a throughput quota. Do not make every
        # queued paper rediscover it, including when its page returns HTTP 200.
        wait = max(900.0, _retry_after(response, 900.0))
        _record_response(service, 403, wait, reason="openreview_challenge" if is_openreview else "access_challenge")
        raise ServiceRequestDeferred(
            f"{service} request deferred: challenge verification required (HTTP {response.status_code}); "
            f"shared cooldown {wait:.0f}s. Use the normal website sign-in/verification flow; do not retry the batch."
        )


def retry_after_from_exception(exc: BaseException, fallback: float = 60.0) -> float:
    """Extract an OpenReview-style wait from an exception without leaking it.

    openreview-py raises RateLimitError instead of returning the underlying
    response, so the normal HTTP Retry-After parser is not available here.
    """
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "headers", None) is not None:
        try:
            return _retry_after(response, fallback)
        except Exception:
            pass
    message = str(exc)
    match = re.search(r"(?:try again in|retry(?:ing)?(?: after| in)?)\s*(\d+(?:\.\d+)?)\s*(?:s|sec|seconds?)", message, re.I)
    if match:
        return max(0.0, float(match.group(1)))
    return fallback


def service_call(service: str, callback: Callable[[], Any], *, max_attempts: int = 3) -> tuple[Any, list[dict[str, Any]]]:
    """Run a non-requests client call through the shared channel governor.

    This is primarily for openreview-py.  It makes authenticated client calls
    share exactly the same cross-thread/process slots and cooldown as direct
    PDF/HTML requests, which prevents one access route from rate-limiting the
    others behind its back.
    """
    history: list[dict[str, Any]] = []
    policy = _request_policy.get()
    policy_attempts = policy.get("max_attempts")
    attempts = max(1, min(3, int(max_attempts or 1), int(policy_attempts or 3)))
    max_wait_seconds = policy.get("max_wait_seconds")
    for attempt in range(1, attempts + 1):
        remaining = _policy_remaining(policy)
        if remaining is not None and remaining <= 0:
            raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
        slot_wait = min(float(max_wait_seconds), remaining) if max_wait_seconds is not None and remaining is not None else (float(max_wait_seconds) if max_wait_seconds is not None else remaining)
        with request_slot(service, max_wait_seconds=slot_wait):
            remaining = _policy_remaining(policy)
            if remaining is not None and remaining <= 0:
                raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
            try:
                result = callback()
                if getattr(result, "status_code", 200) < 400:
                    _record_response(service, 200)
                return result, history
            except ServiceRequestDeferred:
                # The transport already persisted a challenge. Do not replace
                # that diagnosis with a generic 403 cooldown below.
                raise
            except Exception as exc:
                message = str(exc)
                lowered = message.lower()
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                rate_limited = status == 429 or "429" in lowered or "ratelimit" in lowered or "rate limit" in lowered or "too many requests" in lowered
                temporary_http_error = status in {408, 500, 502, 503, 504}
                forbidden = "403" in lowered or "forbidden" in lowered
                if rate_limited or temporary_http_error:
                    code = 429 if rate_limited else status
                    wait_seconds = _throttle_delay(service, retry_after_from_exception(exc, 0.0)) if rate_limited else _response_delay(service, response, attempt)
                    history.append({
                        "attempt": attempt,
                        "error_type": type(exc).__name__,
                        "status_code": code,
                        "retry_after_seconds": wait_seconds,
                        "message": message[:300],
                    })
                    _record_response(service, code, wait_seconds, attempt)
                    if attempt < attempts:
                        # The next request_slot observes the shared cooldown.
                        # Do not sleep separately and double the wait.
                        continue
                elif forbidden:
                    wait_seconds = retry_after_from_exception(exc, 0.0)
                    history.append({
                        "attempt": attempt,
                        "error_type": type(exc).__name__,
                        "status_code": 403,
                        "retry_after_seconds": wait_seconds,
                        "message": message[:300],
                    })
                    _record_response(service, 403, wait_seconds, attempt)
                else:
                    history.append({"attempt": attempt, "error_type": type(exc).__name__, "message": message[:300]})
                setattr(exc, "_taste_retry_history", history)
                raise
    raise RuntimeError(f"{service} client retry loop exited unexpectedly")


class OpenReviewHTTPAdapter(requests.adapters.HTTPAdapter):
    """Govern each SDK wire request, before SDK retries or response parsing."""

    def __init__(self):
        super().__init__(max_retries=0)
        self._history = threading.local()

    @property
    def retry_history(self):
        return getattr(self._history, "value", [])

    @retry_history.setter
    def retry_history(self, value):
        self._history.value = value

    def send(self, request, **kwargs):
        policy = _request_policy.get()
        self.retry_history = []

        def send_once():
            remaining = _policy_remaining(policy)
            if remaining is not None and remaining <= 0:
                raise ServiceRequestDeferred("openreview request deferred: operation wall-clock budget exhausted")
            kwargs["timeout"] = min(DEFAULT_TIMEOUT, max(0.1, remaining)) if remaining is not None else DEFAULT_TIMEOUT
            response = super(OpenReviewHTTPAdapter, self).send(request, **kwargs)
            try:
                chunks = []
                for chunk in response.iter_content(8192):
                    if remaining is not None and _policy_remaining(policy) <= 0:
                        raise ServiceRequestDeferred("openreview response body exceeded the operation budget")
                    chunks.append(chunk)
                response._content = b"".join(chunks)
                response._content_consumed = True
            finally:
                response.close()
            _check_access_challenge("openreview", response)
            if response.status_code in {408, 429, 500, 502, 503, 504}:
                self.retry_history.append({"status_code": response.status_code, "retry_after_seconds": _response_delay("openreview", response, 1),
                                           "method":request.method,"path":urlparse(request.url).path})
                response.raise_for_status()  # service_call persists Retry-After
            _record_response("openreview", response.status_code, _retry_after(response, 0.0) if response.status_code == 403 else _response_delay("openreview", response, 1))
            return response

        try:
            response, history = service_call("openreview", send_once, max_attempts=3)
        except Exception as exc:
            if not getattr(exc, "_taste_retry_history", None):
                exc._taste_retry_history = list(self.retry_history)
            raise
        response._taste_retry_history = history
        return response


def openreview_retry_history(client) -> list[dict[str, Any]]:
    return list(client.session.get_adapter(client.baseurl + "/").retry_history)


def create_openreview_client(*, api_version: int = 2):
    """Install the governor before the SDK constructor's first login request."""
    import openreview
    from .credentials import openreview_settings

    settings = openreview_settings()
    base = openreview.api.OpenReviewClient if api_version == 2 else openreview.Client

    def mount(client):
        if not isinstance(client.session.get_adapter(client.baseurl + "/"), OpenReviewHTTPAdapter):
            adapter = OpenReviewHTTPAdapter()
            # The v1 client logs in through API v2. PDF redirects can use web.
            for host in ("api.openreview.net", "api2.openreview.net", "openreview.net"):
                client.session.mount(f"https://{host}/", adapter)

    class GovernedClient(base):
        def login_user(self, *args, **kwargs):
            mount(self)
            return super().login_user(*args, **kwargs)

    client = GovernedClient(
        baseurl="https://api2.openreview.net" if api_version == 2 else "https://api.openreview.net",
        username=settings["username"] or None, password=settings["password"] or None,
    )
    mount(client)
    return client


def get(url: str, *, params: dict | None = None, headers: dict | None = None, timeout: int = DEFAULT_TIMEOUT, stream: bool = False, url_validator: Callable[[str], Any] | None = None, _redirects_left: int = 10, _cookies=None) -> requests.Response:
    if _cookies is None:_cookies=requests.cookies.RequestsCookieJar()
    service = _effective_service(service_for(url))
    family = _service_family(service)
    if family == "openreview" or family in _RXIV_WEB:
        stream = False  # Keep the slot until the entire PDF/body is consumed.
    merged = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        merged.update(headers)
    response = None
    retry_history = []
    retryable_statuses = {408, 429, 500, 502, 503, 504}
    policy = _request_policy.get()
    configured_attempts = policy.get("max_attempts")
    max_wait_seconds = policy.get("max_wait_seconds")
    # Outer acquisition policies can tighten this cap, never raise it.
    max_attempts = max(1, min(3, int(configured_attempts or 3)))
    candidates = _dblp_url_candidates(url) if family == "dblp" else [url]
    candidate_index = 0
    for attempt in range(1, max_attempts + 1):
        candidate_url = candidates[min(candidate_index, len(candidates) - 1)]
        try:
            remaining = _policy_remaining(policy)
            if remaining is not None and remaining <= 0:
                raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
            slot_wait = min(float(max_wait_seconds), remaining) if max_wait_seconds is not None and remaining is not None else (float(max_wait_seconds) if max_wait_seconds is not None else remaining)
            with request_slot(service, max_wait_seconds=slot_wait):
                remaining = _policy_remaining(policy)
                if remaining is not None and remaining <= 0:
                    raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
                request_timeout = min(float(timeout), max(0.1, remaining)) if remaining is not None else timeout
                bounded_body = remaining is not None and not stream
                if url_validator is not None:
                    url_validator(candidate_url)
                response = requests.get(candidate_url, params=params, headers=merged, cookies=_cookies, timeout=request_timeout, stream=stream or bounded_body, allow_redirects=False)
                _cookies.update(response.cookies)
                if bounded_body:
                    try:
                        chunks = []
                        for chunk in response.iter_content(8192):
                            if _policy_remaining(policy) <= 0:
                                raise ServiceRequestDeferred(f"{service} response body exceeded the operation budget")
                            chunks.append(chunk)
                        response._content = b"".join(chunks)
                        response._content_consumed = True
                    finally:
                        response.close()
                _check_access_challenge(service, response)
                if response.status_code in retryable_statuses:
                    retry_after = _response_delay(service, response, attempt)
                    retry_history.append({"attempt": attempt, "status_code": response.status_code, "retry_after_seconds": retry_after})
                    _record_response(service, response.status_code, retry_after, attempt)
                elif response.status_code == 403:
                    _record_response(service, response.status_code, _retry_after(response, 0.0), attempt)
                else:
                    _record_response(service, response.status_code)
        except requests.RequestException as exc:
            retry_history.append({"attempt": attempt, "error_type": type(exc).__name__, "message": redact_message(exc)[:300]})
            if family == "dblp":
                candidate_index = min(candidate_index + 1, len(candidates) - 1)
            if attempt >= max_attempts:
                raise
            remaining = _policy_remaining(policy)
            time.sleep(min(8.0, float(2 ** (attempt - 1)), remaining if remaining is not None else 8.0))
            continue
        if response.status_code in retryable_statuses and attempt < max_attempts and not (family in _RXIV_WEB and response.status_code == 429):
            if family == "dblp" and response.status_code != 429:
                candidate_index = min(candidate_index + 1, len(candidates) - 1)
            continue
        if response.is_redirect:
            if _redirects_left <= 0:
                raise requests.TooManyRedirects("Literature request exceeded 10 redirects", response=response)
            target = urljoin(response.url or candidate_url, response.headers["Location"])
            if url_validator is not None:
                try:
                    url_validator(target)
                except Exception:
                    response.close()
                    raise
            # Resolve the receiving service after releasing the original slot.
            # Do not forward custom credentials to a different origin.
            origin, destination = urlparse(candidate_url), urlparse(target)
            forwarded_headers = headers if (origin.scheme, origin.netloc) == (destination.scheme, destination.netloc) else None
            redirect_wait = _retry_after(response, 0.0)
            if redirect_wait > 0:
                _record_response(_effective_service(service_for(target)), 503, redirect_wait)
            response.close()
            final = get(target, headers=forwarded_headers, timeout=timeout, stream=stream, url_validator=url_validator, _redirects_left=_redirects_left - 1, _cookies=_cookies)
            final.history = [response, *final.history]
            final._taste_retry_history = retry_history + list(getattr(final, "_taste_retry_history", []))
            return final
        setattr(response, "_taste_retry_history", retry_history)
        return response
    assert response is not None
    return response


def post(url: str, *, params: dict | None = None, json_body: dict | list | None = None, headers: dict | None = None, timeout: int = DEFAULT_TIMEOUT) -> requests.Response:
    service = _effective_service(service_for(url))
    family = _service_family(service)
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    response = None
    retry_history = []
    policy = _request_policy.get()
    configured_attempts = policy.get("max_attempts")
    max_wait_seconds = policy.get("max_wait_seconds")
    attempts = max(1, min(3, int(configured_attempts or 3)))
    for attempt in range(1, attempts + 1):
        try:
            remaining = _policy_remaining(policy)
            if remaining is not None and remaining <= 0:
                raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
            slot_wait = min(float(max_wait_seconds), remaining) if max_wait_seconds is not None and remaining is not None else (float(max_wait_seconds) if max_wait_seconds is not None else remaining)
            with request_slot(service, max_wait_seconds=slot_wait):
                remaining = _policy_remaining(policy)
                if remaining is not None and remaining <= 0:
                    raise ServiceRequestDeferred(f"{service} request deferred: operation wall-clock budget exhausted")
                request_timeout = min(float(timeout), max(0.1, remaining)) if remaining is not None else timeout
                # Current POST callers use exact API endpoints; don't silently
                # repost their payload through an ungoverned redirect.
                response = requests.post(url, params=params, json=json_body, headers=merged, timeout=request_timeout, allow_redirects=False, stream=remaining is not None)
                if remaining is not None:
                    try:
                        chunks = []
                        for chunk in response.iter_content(8192):
                            if _policy_remaining(policy) <= 0:
                                raise ServiceRequestDeferred(f"{service} response body exceeded the operation budget")
                            chunks.append(chunk)
                        response._content = b"".join(chunks)
                        response._content_consumed = True
                    finally:
                        response.close()
                _check_access_challenge(service, response)
                if response.status_code in {408, 429, 500, 502, 503, 504}:
                    retry_after = _response_delay(service, response, attempt)
                    retry_history.append({"attempt": attempt, "status_code": response.status_code, "retry_after_seconds": retry_after})
                    _record_response(service, response.status_code, retry_after, attempt)
                elif response.status_code == 403:
                    _record_response(service, response.status_code, _retry_after(response, 0.0), attempt)
                else:
                    _record_response(service, response.status_code)
        except requests.RequestException as exc:
            retry_history.append({"attempt": attempt, "error_type": type(exc).__name__, "message": redact_message(exc)[:300]})
            if attempt >= attempts:
                raise
            remaining = _policy_remaining(policy)
            time.sleep(min(8.0, float(2 ** (attempt - 1)), remaining if remaining is not None else 8.0))
            continue
        if response.status_code in {408, 429, 500, 502, 503, 504} and attempt < attempts and not (family in _RXIV_WEB and response.status_code == 429):
            continue
        setattr(response, "_taste_retry_history", retry_history)
        return response
    assert response is not None
    return response


def receipt(response: requests.Response) -> dict:
    return redact_receipt({
        "url": response.url,
        "status_code": response.status_code,
        "content_type": str(response.headers.get("Content-Type") or ""),
        "content_length": len(response.content or b""),
        "retry_history": list(getattr(response, "_taste_retry_history", []) or []),
        **({"access_headers": {key: str(response.headers[key]) for key in ("Retry-After", "Server", "CF-Mitigated", "CF-Ray") if key in response.headers}}
           if response.status_code in {403, 429} else {}),
    })
