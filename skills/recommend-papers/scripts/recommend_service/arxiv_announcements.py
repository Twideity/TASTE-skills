"""Read dated arXiv category announcements."""
from bisect import bisect_right
from datetime import date, datetime, timezone
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from . import datacite_arxiv, storage
from .http import arxiv_page_policy, get, redact_message
from .originals import lookup_atom_ids


PAGE_SIZE = 500


def _recent_batches(soup, category, total):
    path = f"/list/{category}/recent"
    batches = []
    for link in soup.select('#dlpage > ul a[href*="#item"]'):
        target = urlsplit(link["href"])
        start = re.fullmatch(r"item(\d+)", target.fragment)
        if target.path != path or not start:
            raise ValueError("Unexpected arXiv recent listing date link")
        day = datetime.strptime(link.get_text(strip=True), "%a, %d %b %Y").date().isoformat()
        batches.append((day, int(start[1])))
    if not batches:
        raise ValueError("Missing arXiv announcement dates")
    dates, starts = zip(*batches)
    if (tuple(sorted(set(dates), reverse=True)) != dates or tuple(sorted(starts)) != starts
            or starts[0] != 1 or starts[-1] > total + 1):
        raise ValueError("Inconsistent arXiv announcement date boundaries")
    return batches


def _replacement_batch(soup, category, total):
    header = soup.select_one("#dlpage > h3")
    if not header or not soup.find("a", href=f"/list/{category}/recent"):
        raise ValueError("Missing arXiv daily listing date or category")
    day = datetime.strptime(header.get_text(strip=True), "Showing new listings for %A, %d %B %Y").date().isoformat()
    link = soup.find("a", string="Replacements")
    start = total + 1
    if link:
        marker = re.fullmatch(r"item(\d+)", urlsplit(link.get("href", "")).fragment)
        if not marker or not 1 <= int(marker[1]) <= total:
            raise ValueError("Invalid arXiv replacement batch boundary")
        start = int(marker[1])
    return [(day, start)]


def _page(html, category, skip, replacements=False):
    soup = BeautifulSoup(html, "html.parser")
    paging = soup.select_one("#dlpage .paging")
    count = re.search(r"Total of (\d+) entries", paging.get_text(strip=True)) if paging else None
    if not count and not (replacements and soup.find("p", string="No updates today.")):
        raise ValueError("Missing arXiv announcement total")
    total = int(count[1]) if count else 0
    batches = _replacement_batch(soup, category, total) if replacements else _recent_batches(soup, category, total)
    dates, starts = zip(*batches)
    rows = []
    members = {}
    entries = soup.select("#dlpage dl dt")
    if len(entries) != min(PAGE_SIZE, total - skip):
        raise ValueError("arXiv listing length disagrees with its page range")
    for number, dt in enumerate(entries, skip + 1):
        link = dt.select_one('a[title="Abstract"]')
        marker = dt.find("a", attrs={"name": True})
        dd = dt.find_next_sibling()
        title = dd.select_one(".list-title") if dd and dd.name == "dd" else None
        if not marker or marker["name"] != f"item{number}" or not link or not title:
            raise ValueError(f"Missing or misplaced arXiv announcement entry {number}")
        key = link.get("id", "")
        if not key or link.get("href") != f"/abs/{key}":
            raise ValueError(f"Inconsistent arXiv announcement ID at entry {number}")
        label = dt.get_text(" ", strip=True)
        cross = re.search(r"\(cross-list from ([\w.-]+)\)", label)
        if replacements:
            replaced = "(replaced)" in label
            if replaced != (number >= starts[0]):
                raise ValueError("arXiv replacement marker disagrees with the batch boundary")
            members[key] = "replace" if replaced else "cross" if cross else "new"
            if not replaced:
                continue
        name = title.get_text(" ", strip=True).removeprefix("Title:").strip()
        if not name:
            raise ValueError(f"Missing title for arXiv:{key}")
        day = dates[bisect_right(starts, number) - 1]
        event = {"date": day, "category": category, "type": "cross_list" if cross else "new"}
        if cross:
            event["from_category"] = cross[1]
        row = {"identity": "arxiv_id:" + key, "identifiers": {"arxiv_id": key}, "venue": "arXiv",
               "url": "https://arxiv.org/abs/" + key, "title": name, "announcement": event}
        if replacements:
            event["type"] = "replacement"
            row["authors"] = [a.get_text(" ", strip=True) for a in dd.select(".list-authors a")]
            row["abstract"] = " ".join(p.get_text(" ", strip=True) for p in dd.select(".meta > p.mathjax"))
            if comment := dd.select_one(".list-comments"):
                row["arxiv_comment"] = comment.get_text(" ", strip=True).removeprefix("Comments:").strip()
            html_link = dt.select_one('a[title="View HTML"]')
            if html_link:
                match = re.fullmatch(r"https://arxiv\.org/html/" + re.escape(key) + r"v([1-9]\d*)", html_link.get("href", ""))
                if match and int(match[1]) >= 2:
                    _pin_version(row, int(match[1]))
        rows.append(row)
    counts = {day: end - start for (day, start), end in zip(batches, (*starts[1:], total + 1))}
    return counts, rows, total, members


def _pin_version(row, number):
    key = row["identifiers"]["arxiv_id"]
    row["identifiers"]["arxiv_versioned_id"] = f"{key}v{number}"
    row["url"] = f"https://arxiv.org/abs/{key}v{number}"
    row["announcement"]["previous_versioned_id"] = f"{key}v{number - 1}"


def _rss_versions(category, members, records):
    url = f"https://rss.arxiv.org/rss/{category}"
    with arxiv_page_policy():
        response = get(url, timeout=25)
        response.raise_for_status()
    channel = ET.fromstring(response.content).find("channel")
    if channel is None or channel.findtext("title") != f"{category} updates on arXiv.org":
        raise ValueError("Unexpected arXiv RSS category")
    observed, versions = {}, {}
    for item in channel.findall("item"):
        key = item.findtext("link", "").removeprefix("https://arxiv.org/abs/")
        kind = item.findtext("{http://arxiv.org/schemas/atom}announce_type")
        if key in observed:
            raise ValueError("Duplicate arXiv RSS entry")
        observed[key] = "replace" if kind == "replace-cross" else kind
        if observed[key] == "replace":
            match = re.fullmatch(r"oai:arXiv\.org:" + re.escape(key) + r"v([1-9]\d*)", item.findtext("guid", ""))
            if not match or int(match[1]) < 2:
                raise ValueError("Unverified replacement version in arXiv RSS")
            versions[key] = int(match[1])
    if observed != members:
        raise ValueError("RSS entries or announcement types differ from the daily listing")
    # On a holiday the feed date can move while the listing stays unchanged.
    # A new paper or an identical pinned replacement identifies the shared batch.
    known = {k: r["identifiers"]["arxiv_versioned_id"] for k, r in records.items() if r["identifiers"].get("arxiv_versioned_id")}
    if not known and "new" not in members.values():
        raise ValueError("No new submission or pinned revision identifies the shared RSS batch")
    if any(v != f"{key}v{versions[key]}" for key, v in known.items()):
        raise ValueError("RSS versions differ from the daily listing")
    for key, row in records.items():
        if key not in known:
            _pin_version(row, versions[key])
            row["announcement"]["version_source"] = url


def _unique_abstracts(entries, keys):
    found = {}
    for entry in entries:
        key = entry["identifiers"]["arxiv_id"]
        if key in keys:
            found[key] = entry if key not in found else None
    return {key: row for key, row in found.items() if row and row.get("abstract")}


def _fill_abstracts(records, gaps):
    keys = list(records)
    for offset in range(0, len(keys), 50):
        batch = keys[offset:offset + 50]
        try:
            native = _unique_abstracts(lookup_atom_ids(batch), batch)
        except Exception as exc:
            if not datacite_arxiv.native_unavailable(exc):
                gaps.append("arXiv abstract lookup: " + (redact_message(exc) or type(exc).__name__))
                continue
            native = {}
        for key, entry in native.items():
            row = records[key]
            if entry.get("title") and row["title"] != entry["title"]:
                row["announcement"]["listed_title"] = row["title"]
            row.update(entry)
            if row.get("published"):
                row["published_date_type"] = "arxiv_v1_submission"
        missing = [key for key in batch if key not in native]
        if not missing:
            continue
        try:
            deposits = _unique_abstracts(datacite_arxiv.lookup_deposits(missing), missing)
        except Exception as exc:
            gaps.append("DataCite abstract lookup: " + (redact_message(exc) or type(exc).__name__))
            continue
        for key, entry in deposits.items():
            source = {"source": datacite_arxiv.SOURCE, "doi": entry["arxiv_doi"]}
            if version := entry["identifiers"].get("arxiv_versioned_id"):
                source["versioned_id"] = version
            row = records[key]
            row.update(abstract=entry["abstract"], published=entry["published"],
                       published_date_type="arxiv_v1_submission", abstract_source=source)
            for field in ("authors", "withdrawal_notice", "publication_dates"):
                if entry.get(field):
                    row[field] = entry[field]


def announcements(category, since, until, *, replacements=False):
    if not re.fullmatch(r"[a-z][a-z0-9-]*(?:\.[A-Za-z][A-Za-z0-9-]*)?", category):
        raise ValueError("Supply one arXiv category, such as cs.CL")
    start, end = date.fromisoformat(since), date.fromisoformat(until)
    if not start <= end <= datetime.now(timezone.utc).date():
        raise ValueError("Use an ordered date range ending no later than today UTC")
    since, until = start.isoformat(), end.isoformat()
    listing = "new" if replacements else "recent"
    url = f"https://arxiv.org/list/{category}/{listing}"
    records = {}
    members = {}
    batches = None
    listing_total = None
    gaps = []
    skip = 0
    pages = 0
    while True:
        try:
            with arxiv_page_policy():
                response = get(url, params={"show": PAGE_SIZE, "skip": skip}, timeout=25)
                response.raise_for_status()
            observed, rows, total, page_members = _page(response.content, category, skip, replacements)
            if batches is not None and (observed != batches or total != listing_total):
                raise ValueError("arXiv's announcement batches changed during pagination")
            selected = [r for r in rows if since <= r["announcement"]["date"] <= until]
            for row in selected:
                key = row["identifiers"]["arxiv_id"]
                if key in records:
                    raise ValueError(f"Repeated arXiv announcement ID {key}")
                records[key] = row
            members.update(page_members)
            batches, listing_total = observed, total
            pages += 1
        except Exception as exc:
            gaps.append(redact_message(exc) or type(exc).__name__)
            break
        skip += PAGE_SIZE
        needed = total if replacements else sum(n for day, n in batches.items() if day >= since)
        if skip >= needed or until < min(batches) or (replacements and since > max(batches)):
            break
    proof = {"source": "arxiv-announcements", "request_url": url, "since": since, "until": until,
             "date_field": "announcement listing date", "scope": {"category": category, "recent_batches": batches},
             "coverage_scope": "New and cross-list entries in this category's recent listing; replacements excluded. A cross-list can concern an older paper.",
             "pages": pages, "snapshot_as_of": storage.now_iso()}
    if replacements:
        proof["coverage_scope"] = "Replacement submissions on this category’s latest daily listing. Compare the listed revision with its predecessor to identify changed results."
    if batches is None:
        return {**proof, "status": "unavailable", "coverage_notices": gaps}
    if since < min(batches):
        gaps.append(f"The listing starts on {min(batches)}; earlier dates are outside its coverage.")
    if until > max(batches):
        gaps.append(f"The latest visible announcement is {max(batches)}; later dates are unconfirmed as of this snapshot.")
    expected = sum(n for day, n in batches.items() if since <= day <= until)
    if len(records) != expected:
        gaps.append(f"Retrieved {len(records)} of {expected} entries declared for the requested listing dates.")
    if replacements:
        unpinned = sum(not r["identifiers"].get("arxiv_versioned_id") for r in records.values())
        if unpinned and len(members) == listing_total:
            try:
                _rss_versions(category, members, records)
            except Exception as exc:
                gaps.append(f"Could not confirm {unpinned} replacement versions from RSS: {redact_message(exc) or type(exc).__name__}")
        elif unpinned:
            gaps.append(f"The partial listing leaves {unpinned} replacement versions unconfirmed.")
    else:
        _fill_abstracts(records, gaps)
    missing = sum(not row.get("abstract") for row in records.values())
    if missing:
        gaps.append(f"{missing} listed papers lack an abstract; their titles and original links are retained.")
    proof.update(status="partial" if gaps else "complete", count=len(records), missing_abstract_count=missing,
                 datacite_abstract_count=sum("abstract_source" in row for row in records.values()),
                 coverage_notices=gaps)
    path = storage.METADATA_CACHE_ROOT / "arxiv" / "announcements" / category / (storage.utc_run_id() + ".json")
    storage.write_json(path, {"receipt": proof, "papers": list(records.values())})
    return {**proof, "metadata_path": str(path)}
