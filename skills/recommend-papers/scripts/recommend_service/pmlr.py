"""Screen a PMLR volume against the publisher's own table of contents."""
import re
from datetime import date
from urllib.parse import urljoin

import requests
import yaml
from bs4 import BeautifulSoup

from . import storage
from .http import ServiceRequestDeferred, bounded_request_policy, get, redact_message
from .metadata import clean

VOLUME = re.compile(r"https://proceedings\.mlr\.press/v([1-9][0-9]*)/?")


def _fetch(url):
    with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=45):
        r = get(url, timeout=30)
        r.raise_for_status()
    if r.status_code != 200 or r.url != url:
        raise ValueError(f"Unexpected publisher response for {url}")
    return r.content


def volume_inventory(locator):
    volume = VOLUME.fullmatch(locator)[1]
    page = f"https://proceedings.mlr.press/v{volume}/"
    soup = BeautifulSoup(_fetch(page), "html.parser")
    rows = {}
    for paper in soup.select(".paper"):
        links = paper.select("a[href]")
        entries = {urljoin(page, a["href"]).replace("http://", "https://", 1) for a in links
                   if a.get_text(strip=True).casefold() == "abs"}
        title = paper.select_one(".title")
        if len(entries) != 1 or title is None or not clean(title.get_text(" ", strip=True)):
            raise ValueError("Incomplete PMLR table-of-contents entry")
        url = entries.pop()
        if not re.fullmatch(re.escape(page) + r"[\w.-]+\.html", url) or url in rows:
            raise ValueError("Repeated or out-of-volume PMLR paper")
        venue = paper.select_one(".info i")
        row = {"identity": url, "url": url, "title": clean(title.get_text(" ", strip=True)),
               "venue": venue.get_text(" ", strip=True) if venue else f"PMLR {volume}"}
        pdfs = {urljoin(page, a["href"]) for a in links if a.get_text(strip=True).casefold() == "download pdf"}
        if len(pdfs) == 1:
            row["pdf_url"] = pdfs.pop()
        rows[url] = row
    if not rows:
        raise ValueError("No usable publisher table of contents at this PMLR volume")

    # Membership comes from the contents. The bulk bibliography supplies abstracts
    # without a network request per paper; an unavailable export still leaves the roster.
    export = urljoin(page, "assets/bib/citeproc.yaml")
    gaps = []
    try:
        if not any(urljoin(page, a["href"]) == export for a in soup.select("a[href]")):
            raise ValueError("The volume does not advertise a Citeproc bibliography")
        entries = yaml.load(_fetch(export), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        if not isinstance(entries, list):
            raise ValueError("Invalid PMLR bibliography")
        records = {}
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError("Invalid PMLR bibliography entry")
            url = str(item["URL"]).replace("http://", "https://", 1)
            if url in records or str(item["volume"]) != volume:
                raise ValueError("Ambiguous PMLR bibliography identity")
            records[url] = item
        if records.keys() != rows.keys():
            gaps.append("Bibliography and table-of-contents URL sets differ")
        for url, row in rows.items():
            item = records.get(url)
            if item is None or clean(item.get("title")) != row["title"]:
                gaps.append(f"Unmatched bibliography entry for {url}")
                continue
            row["abstract"] = clean(item.get("abstract"))
            row["authors"] = [clean(a.get("literal") or f"{a.get('given', '')} {a.get('family', '')}")
                              for a in (item.get("author") or []) if isinstance(a, dict)]
            day = str(item.get("published") or "")[:10]
            if re.fullmatch(r"\d{4}-\d\d-\d\d", day):
                row.update(published=date.fromisoformat(day).isoformat(), published_date_type="proceedings")
    except (ValueError, KeyError, TypeError, yaml.YAMLError, requests.RequestException, ServiceRequestDeferred) as exc:
        gaps.append(redact_message(exc)[:300])
    papers = list(rows.values())
    snapshot = {"status": "partial" if gaps else "complete", "source": page, "generated_at": storage.now_iso(),
                "coverage_scope": "Paper entries in this publisher volume; dates refer to the proceedings.",
                "record_gaps": gaps, "missing_abstract_count": sum(not r.get("abstract") for r in papers),
                "papers": papers}
    path = storage.METADATA_CACHE_ROOT / "pmlr" / f"v{volume}-{storage.stable_hash(papers)[:16]}.json"
    storage.write_json(path, snapshot)
    return snapshot, path
