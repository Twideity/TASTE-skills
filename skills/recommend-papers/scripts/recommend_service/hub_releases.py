"""Look up public Hugging Face repositories citing retained arXiv studies."""
import re

from .http import bounded_request_policy, get, redact_message
from .originals import _identifier


def releases(ids, kind="models", search="", limit=100):
    if kind not in {"models", "datasets"} or not 1 <= limit <= 1000:
        raise ValueError("Use models or datasets and a page size of 1 to 1000")
    papers = []
    for value in ids:
        key = _identifier(value)
        if key.startswith("https://"):
            raise ValueError("The Hub paper filter requires an arXiv ID")
        key = re.sub(r"v\d+$", "", key)
        if key not in papers:
            papers.append(key)

    results = []
    for key in papers:
        tag = "arxiv:" + key
        params = {"filter": tag, "limit": limit}
        if search:
            params["search"] = search
        try:
            with bounded_request_policy(max_attempts=1, max_wait_seconds=3, wall_timeout_seconds=15):
                response = get(f"https://huggingface.co/api/{kind}", params=params, timeout=12)
                response.raise_for_status()
            records = response.json()
            if not isinstance(records, list):
                raise ValueError("Expected a repository list")
            # Check the returned tag as well: a changed or ignored filter must not imply a paper link.
            if any(not row.get("id") or tag not in (row.get("tags") or []) for row in records):
                raise ValueError("Returned repository lacks its ID or the requested paper tag")
            results.append({"paper": key, "status": "ok", "url": response.url,
                            "repositories": [r["id"] for r in records],
                            "next": response.links.get("next", {}).get("url")})
        except Exception as exc:
            results.append({"paper": key, "status": "unavailable", "message": redact_message(exc)[:300]})
    ready = sum(row["status"] == "ok" for row in results)
    status = "ok" if ready == len(results) else "partial" if ready else "unavailable"
    return {"status": status, "kind": kind, "studies": results}
