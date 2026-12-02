"""Read an explicitly selected modern CVF volume or one of its paper pages."""
import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from . import storage
from .channels.cvpr import cvf_index_record
from .channels.runtime import abstract_is_real, checkpointed_details, clean
from .http import ServiceRequestDeferred, bounded_request_policy, get

HOST = "https://openaccess.thecvf.com"
_EVENT = r"(?P<venue>CVPR|ICCV|WACV)(?P<year>[0-9]{4})"
_WORKSHOP = r"(?P<workshop>[A-Za-z0-9_+.-]+)"
VOLUME = re.compile(re.escape(HOST) + "/" + _EVENT + r"(?:(?P<findings>_findings)|_workshops/" + _WORKSHOP + r")?(?:\?day=all)?")
PAPER = re.compile(re.escape(HOST) + "/content/" + _EVENT + r"(?P<track>F|W/" + _WORKSHOP + r")?/html/[^/?#]+_paper\.html")


def _page(page, *, attempts=2):
    with bounded_request_policy(max_attempts=attempts, max_wait_seconds=8, wall_timeout_seconds=45):
        response = get(page, timeout=30)
        response.raise_for_status()
    if response.status_code != 200 or response.url != page:
        raise ValueError(f"Unexpected CVF response for {page}")
    return BeautifulSoup(response.content, "html.parser")


def _paper(page, *, attempts=2):
    soup = _page(page, attempts=attempts)
    title = soup.select_one("#papertitle")
    if not title or not clean(title.get_text(" ", strip=True)):
        raise ValueError("CVF page lacks a paper title")
    abstract = soup.select_one("#abstract")
    text = clean(abstract.get_text(" ", strip=True)) if abstract else ""
    row = {"url": page, "title": clean(title.get_text(" ", strip=True)),
           "authors": [a["content"] for a in soup.select('meta[name="citation_author"][content]')],
           "abstract": text if abstract_is_real(text) else ""}
    if row["abstract"]:
        row["abstract_source"] = page
    prefix = page.split("/html/")[0]
    for link in soup.select("#content a[href]"):
        url = urljoin(page, link["href"])
        label = link.get_text(strip=True).lower()
        if label == "pdf" and url == page.replace("/html/", "/papers/").removesuffix(".html") + ".pdf":
            row["pdf_url"] = url
        if label == "supp" and url.startswith(prefix + "/supplemental/"):
            row.setdefault("attachments", []).append({"kind": "supplement", "url": url})
    citation_url = soup.select_one('meta[name="citation_pdf_url"][content]')
    if citation_url and row.get("pdf_url") and urljoin(page, citation_url["content"]) != row["pdf_url"]:
        raise ValueError("CVF citation PDF differs from the paper link")
    return row


def _volume_abstracts(rows, venue, year):
    pause_reason = ""

    def read_paper(row):
        nonlocal pause_reason
        if pause_reason:
            raise ServiceRequestDeferred(pause_reason)
        try:
            paper = _paper(row["url"], attempts=1)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (403, 429):
                pause_reason = f"CVF detail requests paused after HTTP {exc.response.status_code}"
            raise
        except ServiceRequestDeferred as exc:
            if "429" in str(exc) or "challenge" in str(exc).lower():
                pause_reason = str(exc)
            raise
        if paper["title"] != row["title"]:
            raise ValueError("CVF paper page title differs from the volume entry")
        if not paper["abstract"]:
            raise ValueError("CVF paper page has no usable abstract")
        row["abstract"] = paper["abstract"]
        if not row.get("pdf_url") and paper.get("pdf_url"):
            row["pdf_url"] = paper["pdf_url"]
        if paper.get("attachments"):
            row.setdefault("metadata", {})["attachments"] = paper["attachments"]

    counts = checkpointed_details({"venue_id": venue, "years": [year]}, rows,
                                  adapter="cvf_volume_html", enrich=read_paper, workers=3)
    for row in rows:
        # Keep the published record identical when restored from a detail checkpoint.
        details = row.pop("metadata", {})
        if not row.get("identifiers"):
            row.pop("identifiers", None)
        if row["abstract"]:
            row["abstract_source"] = row["url"]
        if details.get("attachments"):
            row["attachments"] = details["attachments"]
        if details.get("detail_error"):
            row["metadata"] = {"detail_error": details["detail_error"]}
    return counts, pause_reason


def inventory(locator, *, abstracts=False):
    volume = VOLUME.fullmatch(locator)
    item = volume or PAPER.fullmatch(locator)
    event = item["venue"] + item["year"]
    workshop = item["workshop"]
    if workshop in {".", ".."}:
        raise ValueError("Invalid CVF workshop name")
    page = locator if not volume or workshop else locator.split("?")[0] + "?day=all"
    counts, pause_reason = None, ""
    if volume:
        soup = _page(page)
        track = "W/" + workshop if workshop else "F" if item["findings"] else ""
        prefix = f"{HOST}/content/{event}{track}/html/"
        rows = []
        for entry in soup.select("dt.ptitle"):
            link = entry.select_one("a[href]")
            if not link:
                raise ValueError("CVF volume contains a paper entry without its link")
            row = cvf_index_record(link, page)
            if not row["url"].startswith(prefix) or not PAPER.fullmatch(row["url"]):
                raise ValueError(f"Paper link outside this CVF volume: {row['url']}")
            if row["pdf_url"] != row["url"].replace("/html/", "/papers/").removesuffix(".html") + ".pdf":
                row.pop("pdf_url")
            rows.append(row)
        if not rows or len({row["url"] for row in rows}) != len(rows):
            raise ValueError("CVF volume has an empty or ambiguous paper list")
        if abstracts:
            counts, pause_reason = _volume_abstracts(rows, item["venue"], int(item["year"]))
            scope = "All entries in the official CVF volume, with abstracts from verified paper pages where available."
        else:
            scope = "Official CVF title and author index. Open individual paper URLs for abstracts and supplements."
    else:
        track = item["track"] or ""
        rows = [_paper(page)]
        scope = "One paper page in the official CVF proceedings."
    label = f"Workshop {workshop}" if workshop else "Findings" if track == "F" else "Main Conference"
    for row in rows:
        row.update(identity=row["url"], venue=f"{item['venue']} {label}", year=int(item["year"]))
    missing = sum(not row["abstract"] for row in rows)
    snapshot = {"source": page, "status": "partial" if missing else "complete", "coverage_scope": scope,
                "generated_at": storage.now_iso(), "missing_abstract_count": missing, "papers": rows}
    if counts is not None:
        snapshot["detail_counts"] = counts
    if pause_reason:
        snapshot["coverage_notices"] = [pause_reason]
    path = storage.METADATA_CACHE_ROOT / "cvf-volumes" / f"{event}-{storage.stable_hash(rows)[:16]}.json"
    storage.write_json(path, snapshot)
    return snapshot, path
