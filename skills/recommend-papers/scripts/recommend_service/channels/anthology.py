"""Official annual ACL Anthology proceedings and venue-specific Findings volumes."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from .. import storage
from ..http import bounded_request_policy, get, receipt
from .runtime import (
    AuthoritativeEmptyCatalog, IncompleteCatalogError, abstract_is_real,
    checkpointed_details, clean, finish, set_track, worker_count,
)
from .shared import acl_pdf_abstract

ACL_CATALOG_PROOF = "official_acl_proceedings_and_acl_findings_xml_exhausted"
XML_ROOT = "https://raw.githubusercontent.com/acl-org/acl-anthology/master/data/xml"


def _text(node):
    return clean("".join(node.itertext())) if node is not None else ""


def _detail(row):
    response = get(row["url"], timeout=45)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    node = soup.select_one("#abstract, .card-body.acl-abstract, div.acl-abstract")
    if node:
        row["abstract"] = re.sub(r"^abstract\s*[:—-]?\s*", "", clean(node.get_text(" ", strip=True)), flags=re.I)
    if not abstract_is_real(row.get("abstract")):
        acl_pdf_abstract(row)
    row["metadata"]["detail_receipt"] = receipt(response)


def _collection_root(response, collection_id):
    response.raise_for_status()
    if response.status_code != 200:
        raise IncompleteCatalogError(f"Incomplete Anthology response for {collection_id}: HTTP {response.status_code}")
    root = ET.fromstring(response.content)
    if root.tag != "collection" or root.get("id") != collection_id or root.find("volume") is None:
        raise IncompleteCatalogError(f"Unexpected Anthology collection for {collection_id}")
    return root


def _attachments(paper):
    files = []
    for node in paper.findall("attachment"):
        name = _text(node)
        entry = {"kind": node.get("type") or "attachment", "crc32": node.get("hash")}
        if re.fullmatch(r"https?://[^\s]+", name):
            entry["url"] = name
        elif name and "/" not in name and "\\" not in name and name not in (".", ".."):
            entry["url"] = "https://aclanthology.org/attachments/" + quote(name, safe="")
        else:
            entry.update(status="unresolved_locator", declared_name=name)
        files.append(entry)
    return files


def _volume_rows(volume, collection_id, venue, track, source):
    volume_id = volume.get("id")
    url = f"{XML_ROOT}/{collection_id}.xml"
    rows, seen = [], set()
    for paper in volume.findall("paper"):
        number = clean(paper.get("id"))
        anthology_id = f"{collection_id}-{volume_id}.{number}"
        explicit_id = clean(paper.findtext("url")).strip("/")
        if not number.isdigit() or (explicit_id and explicit_id != anthology_id) or anthology_id in seen:
            raise IncompleteCatalogError(f"Inconsistent paper identity in {collection_id}: {anthology_id}")
        seen.add(anthology_id)
        authors = [
            clean(" ".join(_text(author.find(key)) for key in ("first", "middle", "last")))
            for author in paper.findall("author")
        ]
        row = {
            "title": _text(paper.find("title")), "abstract": _text(paper.find("abstract")),
            "authors": [name for name in authors if name], "published": "", "year": int(collection_id[:4]),
            "url": f"https://aclanthology.org/{anthology_id}/",
            "pdf_url": f"https://aclanthology.org/{anthology_id}.pdf",
            "venue": venue, "categories": [track],
            "identifiers": {"doi": clean(paper.findtext("doi")), "acl_anthology_id": anthology_id},
            "metadata": {"official_xml": url, "anthology_collection": collection_id, "anthology_volume": volume_id},
        }
        row["metadata"]["attachments"] = _attachments(paper)
        pdf = paper.find("pdf")
        if pdf is not None and pdf.get("hash"):
            row["metadata"]["pdf_crc32"] = pdf.get("hash")
        if not row["title"]:
            raise IncompleteCatalogError(f"Missing title for {anthology_id}")
        set_track(row, track, source=source)
        rows.append(row)
    return rows


def _event_volume(section, page, year):
    """Read the event's embedded volume, including its per-paper abstract cards."""
    heading = section.select_one("h4 > a[href]")
    match = heading and re.fullmatch(r"/volumes/([A-Za-z0-9.-]+)/", heading["href"])
    if not match:
        raise ValueError("Missing official volume link")
    volume = match[1]
    title = clean(heading.get_text())
    if "." in volume:
        year = int(volume.split(".", 1)[0])
    volume_url = urljoin(page, heading["href"])
    # Modern IDs append ".1" to the volume; older IDs append a zero-padded number.
    separator = r"\." if "." in volume else ""
    pattern = re.compile(r"/" + re.escape(volume) + separator + r"(\d+)/")
    papers, seen = [], set()
    abstracts = {card["id"]: card for card in section.select(".abstract-collapse[id]")}
    for link in section.select("strong > a[href]"):
        number = pattern.fullmatch(link["href"])
        if not number or link["href"] in seen:
            raise ValueError(f"Unexpected or duplicate paper link {link['href']}")
        seen.add(link["href"])
        if int(number[1]) == 0:  # Front matter is included in each volume badge.
            continue
        paper_id = link["href"].strip("/")
        paper_url = urljoin(page, link["href"])
        author_line = link.parent.parent
        abstract = abstracts.get("abstract-" + paper_id.replace(".", "--"))
        paper_title = clean(link.get_text())
        if not paper_title:
            raise ValueError(f"Missing paper title for {paper_id}")
        paper_box = author_line.parent
        row = {"identity": "url:" + paper_url, "source_type": "venue", "channel": "anthology",
               "title": paper_title, "url": paper_url, "venue": title, "year": year,
               "authors": [clean(a.get_text()) for a in author_line.select('a[href^="/people/"]')],
               "abstract": clean(abstract.get_text()) if abstract else "",
               "identifiers": {"acl_anthology_id": paper_id}, "metadata": {"volume_url": volume_url}}
        pdf = paper_box.select_one('a[aria-label="Open PDF"][href]')
        if pdf:
            row["pdf_url"] = urljoin(page, pdf["href"])
            row["metadata"]["proceedings_pdf_url"] = row["pdf_url"]
        row["metadata"]["attachments"] = [
            {"url": urljoin(page, a["href"]), "kind": a.get("title") or "attachment"}
            for a in paper_box.select("a.text-bg-attachment[href]")
        ]
        set_track(row, title, source="acl_anthology_volume")
        papers.append(row)
    return volume_url, len(seen), papers


def _event_inventory(event):
    page = f"https://aclanthology.org/events/{event}/"
    # An event embeds thousands of full abstracts; allow a sustained transfer while retaining the idle timeout.
    with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=180):
        response = get(page, timeout=30)
        response.raise_for_status()
    if response.status_code != 200 or response.url != page:
        raise ValueError(f"Unexpected Anthology event response for {page}")
    soup = BeautifulSoup(response.content, "html.parser")
    # Some event headings include a location and dates before the statistics.
    stats = re.compile(r"([\d,]+) volumes?\s*·\s*([\d,]+) papers?\b")
    totals = next((m for p in soup.select("#main > p") if (m := stats.search(p.get_text()))), None)
    contents = soup.select("h4.card-title + ul > li")
    if not contents:
        raise ValueError("Anthology event lacks its official volume index")
    sections = {section["id"]: section for section in soup.select("#main > div[id]")}
    papers, volumes, gaps = [], {}, []
    scope = f"Volumes listed on {page}, excluding front matter."
    if totals:
        expected_volumes, expected_papers = (int(v.replace(",", "")) for v in totals.groups())
        scope = f"All {expected_volumes} volumes listed on {page} ({expected_papers} advertised papers, excluding front matter)."
        if len(contents) != expected_volumes:
            gaps.append(f"Event lists {len(contents)} of {expected_volumes} advertised volumes")
    else:
        gaps.append("Official event totals unavailable; only the listed volumes could be checked")
    for item in contents:
        link = item.select_one('a[href^="#"]')
        section = sections.get(link["href"][1:]) if link else None
        label = clean(link.get_text() if link else item.get_text())
        if section is None:
            gaps.append(f"Missing volume section: {label}")
            continue
        try:
            url, entries, rows = _event_volume(section, page, int(event[-4:]))
            if url in volumes:
                raise ValueError("Duplicate volume link")
        except ValueError as exc:
            gaps.append(f"{label}: {exc}")
            continue
        count = item.select_one("span.badge")
        badge = count and re.fullmatch(r"([\d,]+)\s+papers?", clean(count.get_text()))
        if not badge or int(badge[1].replace(",", "")) != entries:
            gaps.append(f"{url}: {entries} volume entries read; badge says {count.get_text() if count else 'unknown'}")
        volumes[url] = {"title": label, "papers": len(rows)}
        papers.extend(rows)
    if totals and len(papers) != expected_papers:
        gaps.append(f"Read {len(papers)} of {expected_papers} advertised papers")
    snapshot = {"source": page, "status": "partial" if gaps else "complete", "generated_at": storage.now_iso(),
                "coverage_scope": scope,
                "volumes": volumes, "record_gaps": gaps, "missing_abstract_count": sum(not r["abstract"] for r in papers),
                "papers": papers}
    path = storage.METADATA_CACHE_ROOT / "anthology" / f"{event}-{storage.stable_hash([volumes, gaps, papers])[:16]}.json"
    storage.write_json(path, snapshot)
    return snapshot, path


def volume_inventory(locator):
    """Read an official event page or a named modern proceedings volume."""
    from ..metadata import normalize

    event = re.fullmatch(r"https://aclanthology\.org/events/([a-z0-9][a-z0-9-]*-\d{4})/?", locator)
    if event:
        return _event_inventory(event[1])
    match = re.fullmatch(r"https://aclanthology\.org/(?:volumes/)?(\d{4}\.[a-z0-9]+)-([a-z0-9][a-z0-9-]*)/?", locator)
    if not match:
        raise ValueError("Use an official ACL Anthology event URL, a modern volume URL, or a local metadata file")
    collection_id, volume_id = match.groups()
    url = f"{XML_ROOT}/{collection_id}.xml"
    with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=35):
        response = get(url, timeout=25)
        root = _collection_root(response, collection_id)
    volumes = [v for v in root.findall("volume") if v.get("id") == volume_id]
    if len(volumes) != 1:
        raise ValueError(f"No unique volume {volume_id} in {collection_id}")
    volume = volumes[0]
    title = _text(volume.find("meta/booktitle")) or f"{collection_id}-{volume_id}"
    rows = _volume_rows(volume, collection_id, title, title, "acl_anthology_volume")
    if not rows:
        raise IncompleteCatalogError(f"No paper entries in {collection_id}-{volume_id}")
    snapshot = {"status": "complete", "source": url, "volume": f"{collection_id}-{volume_id}",
                "generated_at": storage.now_iso(), "missing_abstract_count": sum(not r["abstract"] for r in rows),
                "papers": [normalize(r, "venue") for r in rows]}
    path = storage.METADATA_CACHE_ROOT / "anthology" / f"{collection_id}-{volume_id}.json"
    storage.write_json(path, snapshot)
    return snapshot, path


def fetch_collections(spec, venue, volume_track, request_xml):
    year = int(spec["years"][0])
    rows, requests = [], []
    for collection in (venue, "findings"):
        findings = collection == "findings"
        collection_id = f"{year}.{collection}"
        url = f"{XML_ROOT}/{collection_id}.xml"
        response = request_xml(url, timeout=90)
        proof = {**receipt(response), "collection": collection_id, "volumes": {}}
        requests.append(proof)
        if response.status_code == 404:
            continue
        root = _collection_root(response, collection_id)
        for volume in root.findall("volume"):
            volume_id = clean(volume.get("id"))
            if findings and volume_id != venue:
                continue
            papers = volume.findall("paper")
            if not volume_id or volume_id in proof["volumes"] or (venue == "acl" and not papers):
                raise IncompleteCatalogError(f"Invalid or empty Anthology volume in {collection_id}: {volume_id}")
            proof["volumes"][volume_id] = len(papers)
            track = f"Findings of {venue.upper()}" if findings else volume_track(volume_id)
            source = "acl_anthology_volume" if venue == "acl" and not findings else "acl_anthology_collection"
            rows.extend(_volume_rows(volume, collection_id, venue.upper(), track, source))


    if venue == "acl" and requests[0]["status_code"] == 404 and (rows or year < 2020):
        raise IncompleteCatalogError(f"Modern ACL proceedings XML is missing for {year}")
    if not rows:
        raise AuthoritativeEmptyCatalog(f"ACL Anthology has no {venue.upper()} proceedings or Findings papers for {year}")
    missing = [row for row in rows if not abstract_is_real(row["abstract"])]
    checkpointed_details(spec, missing, adapter="acl_anthology", enrich=_detail, workers=worker_count(spec, 8))
    rows, proof = finish(
        spec, rows, adapter="acl_anthology", requests=requests,
        proof=ACL_CATALOG_PROOF if venue == "acl" else "official_acl_anthology_xml_exhausted_and_all_abstracts_present",
        discovered_count=sum(sum(request["volumes"].values()) for request in requests),
    )
    proof["coverage_scope"] = (
        f"All {year}.{venue} proceedings volumes and the {venue} volume of {year}.findings when present. "
        "Separately published co-located workshop collections are excluded."
    )
    return rows, proof
