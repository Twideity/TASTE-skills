"""Read known arXiv and selected proceedings originals using the verified full-text cache."""
from pathlib import Path
import hashlib
import re
import tempfile
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

from . import cvf, fulltext, storage
from .arxiv_attachments import arxiv_attachments
from .channels import anthology, channel_for_paper
from .channels.arxiv import parse_atom_entries
from .channels.proceedings import ANTHOLOGY, PMLR, official_pdfs
from .channels.shared import _metadata_value, metadata_authors
from .datacite_arxiv import ARXIV_DOI, native_unavailable
from .http import ServiceRequestDeferred, bounded_request_policy, get, redact_message
from .journal_original import journal_attachments, journal_identifier, journal_paper
from .metadata import normalize
from .proceedings_attachments import fetch_attachments


def _identifier(value):
    value = value.strip()
    if key := journal_identifier(value):
        if arxiv := ARXIV_DOI.fullmatch(key):
            return arxiv[1]  # arXiv deposit DOIs always refer to the latest version.
        if key.startswith("10.18653/"):
            anthology_id = key.removeprefix("10.18653/").removeprefix("v1/")
            page = f"https://aclanthology.org/{anthology_id}/"
            if ANTHOLOGY.fullmatch(page):
                return page
        return key
    if "://" in value:
        url = urlsplit(value)
        if url.scheme in ("http", "https") and not url.query and not url.fragment:
            page = "https://" + url.netloc.lower() + url.path
            if ANTHOLOGY.fullmatch(page.rstrip("/") + "/"):
                return page.rstrip("/") + "/"
            if official_pdfs(page):
                return page
        route = re.fullmatch(r"/(abs|pdf|html)/(.+)", url.path)
        if (url.scheme not in ("https", "http") or url.netloc.lower() not in ("arxiv.org", "www.arxiv.org")
                or not route or url.query or (url.fragment and route[1] != "html"
                and not re.fullmatch(r"page=[1-9][0-9]*", url.fragment))):
            raise ValueError("Use an arXiv ID/URL, journal DOI or PMC record, or an official PMLR, modern ACL Anthology or CVF paper page")
        value = route[2].removesuffix(".pdf") if route[1] == "pdf" else route[2]
    else:
        value = re.sub("^arxiv:", "", value, flags=re.I)
    if not re.fullmatch(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.-]*/[0-9]{7})(?:v[1-9][0-9]*)?", value, re.I):
        raise ValueError("Invalid arXiv ID or version")
    return value.lower()


def _paper_page(page):
    with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=40):
        response = get(page, timeout=25)
        response.raise_for_status()
    if response.status_code != 200 or response.url != page:
        raise ValueError("Publisher landing page identity differs from the requested paper")
    return BeautifulSoup(response.content, "html.parser")


def _pmlr_original(page):
    soup = _paper_page(page)
    if _metadata_value(soup, "citation_abstract_html_url") != page:
        raise ValueError("PMLR landing page identity differs from the requested paper")
    venue = _metadata_value(soup, "citation_conference_title")
    if not venue:
        raise ValueError("PMLR page lacks its conference title")
    title, authors = _metadata_value(soup, "citation_title"), metadata_authors(soup)
    if not title or not authors:
        raise ValueError("PMLR page lacks the paper title or authors")
    declared = [_metadata_value(soup, "citation_pdf_url")]
    declared.extend(a["href"] for a in soup.select("a[href]") if a.get_text(" ", strip=True).casefold() == "download pdf")
    urls = {urljoin(page, href).replace("http://", "https://", 1) for href in declared if href}
    if len(urls) != 1 or not urls <= official_pdfs(page):
        raise ValueError("No unambiguous publisher PDF matching the PMLR volume and paper")
    pdf_url = urls.pop()
    extras = []
    for link in soup.select("#extras a[href]"):
        url = urljoin(page, link["href"])
        label = link.get_text(" ", strip=True)
        if label and urlsplit(url).scheme in {"http", "https"} and url.replace("http://", "https://", 1) != pdf_url:
            extras.append({"kind": label, "url": url})
    icml = venue.casefold() == "international conference on machine learning"
    channel = "icml" if icml else "pmlr"
    return normalize({"channel": channel, "venue": "ICML" if icml else venue, "title": title, "authors": authors,
                      "published": _metadata_value(soup, "citation_publication_date").replace("/", "-"),
                      "url": page, "pdf_url": pdf_url, "metadata": {"proceedings_pdf_url": pdf_url, "attachments": extras}}, channel)


def _anthology_checksums(acl_id, collection_cache):
    volume_id, number = acl_id.rsplit(".", 1)
    collection, volume = volume_id.split("-", 1)
    xml_url = f"{anthology.XML_ROOT}/{collection}.xml"
    if collection not in collection_cache:
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=6, wall_timeout_seconds=35):
                response = get(xml_url, timeout=25)
                response.raise_for_status()
            if response.url != xml_url:
                raise ValueError("ACL Anthology collection URL mismatch")
            collection_cache[collection] = anthology._collection_root(response, collection)
        except (requests.RequestException, ServiceRequestDeferred) as exc:
            collection_cache[collection] = redact_message(exc)[:300]
    root = collection_cache[collection]
    if isinstance(root, str):
        return {"checksum_source": xml_url, "checksum_lookup_error": root}, []
    papers = root.findall(f"./volume[@id='{volume}']/paper[@id='{number}']")
    if len(papers) != 1 or papers[0].findtext("url", acl_id).strip("/") != acl_id:
        raise ValueError("ACL Anthology XML does not uniquely identify the requested paper")
    pdf = papers[0].find("pdf")
    checksum = pdf.get("hash") if pdf is not None else None
    return {"checksum_source": xml_url, "pdf_crc32": checksum}, anthology._attachments(papers[0])


def _anthology_original(page, collection_cache):
    soup = _paper_page(page)
    canonical = soup.select_one('link[rel="canonical"][href]')
    if not canonical or urljoin(page, canonical["href"]) != page:
        raise ValueError("ACL Anthology canonical URL differs from the requested paper")
    title, authors = _metadata_value(soup, "citation_title"), metadata_authors(soup)
    venue = _metadata_value(soup, "citation_conference_title", "citation_journal_title")
    pdf = _metadata_value(soup, "citation_pdf_url")
    if not title or not authors or not venue or pdf not in official_pdfs(page):
        raise ValueError("Incomplete or conflicting ACL Anthology paper identity")
    acl_id = ANTHOLOGY.fullmatch(page)[1]
    extras = {}
    for link in soup.select("a.btn-attachment[href]"):
        url = urljoin(page, link["href"])
        if urlsplit(url).scheme in ("http", "https"):
            entry = extras.setdefault(url, {"kind": "attachment", "url": url})
            if link.get("title"):
                entry["kind"] = link.get_text(" ", strip=True) or entry["kind"]
    checksums, declared = _anthology_checksums(acl_id, collection_cache)
    for entry in declared:
        if entry.get("url"):
            current = extras.setdefault(entry["url"], {})
            current.update(entry)
    return normalize({"channel": "anthology", "venue": venue, "title": title, "authors": authors, "url": page,
                      "pdf_url": pdf, "year": int(acl_id[:4]),
                      "published": _metadata_value(soup, "citation_publication_date").replace("/", "-"),
                      "identifiers": {"acl_anthology_id": acl_id, "doi": _metadata_value(soup, "citation_doi")},
                      "metadata": {**checksums, "proceedings_pdf_url": pdf, "attachments": list(extras.values())}}, "anthology")


def _proceedings_original(page, collection_cache):
    if PMLR.fullmatch(page):
        return _pmlr_original(page)
    if ANTHOLOGY.fullmatch(page):
        return _anthology_original(page, collection_cache)
    event = cvf.PAPER.fullmatch(page)
    row = cvf._paper(page)
    if not row["authors"] or not row.get("pdf_url"):
        raise ValueError("CVF page lacks authors or a matching primary PDF link")
    track = f"Workshop {event['workshop']}" if event["workshop"] else "Findings" if event["track"] else "Main Conference"
    attachments = row.pop("attachments", [])
    return normalize({**row, "channel": "cvf", "venue": f"{event['venue']} {track}", "year": int(event["year"]),
                      "metadata": {"proceedings_pdf_url": row["pdf_url"], "attachments": attachments}}, "cvf")


def _pinned_hit(version):
    stub = {"channel": "arxiv", "identifiers": {"arxiv_versioned_id": version}}
    manifest = storage.read_json(fulltext.cache_directory(stub) / "acquisition.json", {})
    paper = manifest.get("paper") if isinstance(manifest, dict) else None
    if (not isinstance(paper, dict) or not isinstance(paper.get("identifiers"), dict)
            or paper["identifiers"].get("arxiv_versioned_id") != version
            or not paper.get("title") or not paper.get("authors") or channel_for_paper(paper).id != "arxiv"):
        return None
    return fulltext.cached(paper)


def _result(paper, acquired):
    channel = channel_for_paper(paper).id
    row = {"status": acquired["status"], "channel": channel, "title": paper["title"],
           "authors": paper["authors"], "url": paper["url"], "published": paper.get("published")}
    if channel == "arxiv":
        ids = paper["identifiers"]
        row.update(arxiv_versioned_id=ids["arxiv_versioned_id"], published_date_type="arxiv_v1_submission", updated=paper.get("updated"),
                   doi=ids.get("doi"), journal_ref=(paper.get("metadata") or {}).get("arxiv_journal_ref"))
        if paper.get("arxiv_comment"):
            row["arxiv_comment"] = paper["arxiv_comment"]
        row.update((paper.get("metadata") or {}).get("arxiv_submission_history", {}))
    else:
        row["venue"] = paper.get("venue")
        if paper.get("pdf_url"):
            row["pdf_url"] = paper["pdf_url"]
        if raw_date := (paper.get("metadata") or {}).get("published_raw"):
            row.update(published_raw=raw_date, published_precision=paper["published_precision"])
        if paper.get("year"):
            row["year"] = paper["year"]
        for attempt in (acquired.get("attempts") or {}).get(acquired.get("text_kind"), []):
            if attempt.get("accepted"):
                if attempt.get("url"):
                    row["fulltext_url"] = attempt["url"]
                if attempt.get("verified_crc32"):
                    row["verified_crc32"] = attempt["verified_crc32"]
                if attempt.get("pmc_source"):
                    row["pmc_source"] = attempt["pmc_source"]
                break
        if (paper.get("identifiers") or {}).get("doi"):
            row["doi"] = paper["identifiers"]["doi"]
        for key in ("checksum_source", "checksum_lookup_error", "pdf_crc32"):
            if (paper.get("metadata") or {}).get(key):
                row[key] = paper["metadata"][key]
        if "attachments" in (paper.get("metadata") or {}):
            row["attachments"] = paper["metadata"]["attachments"]
    for key in ("cache_status", "text_kind", "pdf_path", "text_path", "pdf_sha256", "failure_kind"):
        if acquired.get(key):
            row[key] = acquired[key]
    return row


def _fetch_original(paper):
    try:
        result = fulltext.cached(paper)
        if not result:
            with tempfile.TemporaryDirectory(prefix="original-read-", dir=storage.WORK_ROOT) as tmp:
                directory = Path(tmp)
                with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=60):
                    result = fulltext.acquire(paper, directory)
                result = fulltext.publish_cache(paper, directory, result)
        return _result(paper, result)
    except Exception as exc:
        return {**_result(paper, {"status": "acquisition_failed"}), "message": redact_message(exc)[:300]}


def _abstract_original(key):
    from .arxiv_skim import _abstract_page

    return _original_from_abstract(*_abstract_page(key))


def _original_from_abstract(soup, history):
    url = history["version_status_url"]
    version = _identifier(url)
    base = re.sub(r"v[0-9]+$", "", version)
    history.update(metadata_source="arxiv_abstract_page", version_checked_at=storage.now_iso())
    title, authors = _metadata_value(soup, "citation_title"), metadata_authors(soup)
    byline = [link.get_text(" ", strip=True) for link in soup.select("#abs .authors > a")]
    if byline and all(byline) and (not authors or len(byline) == len(authors)):
        authors = byline  # The visible byline uses the same name order as the Atom feed.
    if history["version_status"] == "withdrawn":
        return {"status": "withdrawn", "url": url, "title": title, "authors": authors,
                "arxiv_versioned_id": version, **history}
    if not title or not authors:
        raise ValueError("arXiv abstract page lacks the paper title or authors")
    journal_ref = soup.select_one("#abs td.jref")
    # The citation PDF link can point at the latest version even on a historical abstract.
    paper = normalize({"title": title, "authors": authors, "url": url, "venue": "arXiv",
                       "pdf_url": "https://arxiv.org/pdf/" + version,
                       "abstract": _metadata_value(soup, "citation_abstract"),
                       "published": _metadata_value(soup, "citation_date").replace("/", "-"),
                       "updated": _metadata_value(soup, "citation_online_date").replace("/", "-"),
                       "identifiers": {"arxiv_id": base, "arxiv_versioned_id": version,
                                       "doi": _metadata_value(soup, "citation_doi")},
                       "metadata": {"arxiv_submission_history": history,
                                    "arxiv_journal_ref": journal_ref.get_text(" ", strip=True) if journal_ref else None}}, "arxiv")
    return {**_fetch_original(paper), **history}


def _layout_text(row):
    """Generate a reading copy without changing the text used for identity validation."""
    import pymupdf as fitz

    data = Path(row["pdf_path"]).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != row["pdf_sha256"]:
        raise ValueError("PDF changed since verification")
    with fitz.open(stream=data, filetype="pdf") as document:
        pages = [f"=== PDF page {page.number + 1} ===\n{page.get_text(sort=True)}" for page in document]
    path = storage.write_text(storage.CACHE_ROOT / "layouts" / (digest + ".txt"), "\n\n".join(pages))
    return str(path)


def _inventory_versions(paths, wanted):
    """Reuse exact arXiv metadata; the PDF still goes through normal identity and byte checks."""
    records, unreadable = {}, []
    if not wanted:
        return records, unreadable
    for path in paths:
        inventory = storage.read_json(path, None)
        if not isinstance(inventory, dict) or not isinstance(inventory.get("papers"), list):
            unreadable.append(str(path))
            continue
        for row in inventory["papers"]:
            if not isinstance(row, dict) or not isinstance(row.get("identifiers"), dict):
                continue
            ids = row["identifiers"]
            version = ids.get("arxiv_versioned_id")
            if (version not in wanted or (row.get("channel") or row.get("source_type")) != "arxiv"
                    or ids.get("arxiv_id") != re.sub(r"v[0-9]+$", "", version)
                    or row.get("url") != "https://arxiv.org/abs/" + version
                    or not row.get("title") or not isinstance(row.get("authors"), list) or not any(row["authors"])):
                continue
            paper = {k: row[k] for k in ("title", "authors", "published", "updated", "abstract", "url", "categories", "arxiv_comment") if k in row}
            meta = row.get("metadata") or {}
            paper.update(channel="arxiv", venue="arXiv", identifiers=dict(ids), pdf_url="https://arxiv.org/pdf/" + version,
                         metadata={k:meta[k] for k in ("arxiv_journal_ref", "official_short_abstract") if meta.get(k)})
            if version in records:
                previous = records[version]
                if (not previous or any(previous[k] != paper[k] for k in ("title", "authors")) or
                        (previous["identifiers"].get("doi") and ids.get("doi") and
                         previous["identifiers"]["doi"].casefold() != ids["doi"].casefold())):
                    records[version] = None  # Re-check contradictory records in the official index.
                    continue
                for k in ("published", "updated", "abstract", "arxiv_comment"):
                    paper[k] = paper.get(k) or previous.get(k)
                paper["categories"] = sorted(set(paper.get("categories") or []) | set(previous.get("categories") or []))
                paper["identifiers"]["doi"] = ids.get("doi") or previous["identifiers"].get("doi", "")
                paper["metadata"] = {**previous["metadata"], **paper["metadata"]}
            records[version] = normalize(paper, "arxiv")
    return records, unreadable


def lookup_atom_ids(batch):
    with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=40):
        response = get("https://export.arxiv.org/api/query",
                       params={"id_list": ",".join(batch), "max_results": len(batch)}, timeout=25)
        response.raise_for_status()
    feed = ET.fromstring(response.content)
    if feed.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("arXiv ID lookup did not return an Atom feed")
    return parse_atom_entries(feed)


def originals(inputs, *, layout=False, inventories=(), attachments=False):
    results, keys, unresolved = {}, [], {}
    collections = {}
    arxiv_keys = []
    for value in inputs:
        try:
            locator = _identifier(value)
        except ValueError as exc:
            keys.append(value)
            results[value] = {"status": "invalid_input", "message": str(exc)}
            continue
        # Preserve the requested DOI separately from its possible Anthology page.
        # A direct URL can still be read if that page declares another DOI or none.
        acl_doi = journal_identifier(value) if ANTHOLOGY.fullmatch(locator) else None
        key = acl_doi or locator
        keys.append(key)
        if key in unresolved or key in results:
            continue
        proceedings = locator.startswith("https://") and bool(official_pdfs(locator))
        if proceedings or journal_identifier(key):
            try:
                if proceedings:
                    paper = _proceedings_original(locator, collections)
                    if acl_doi and (paper["identifiers"].get("doi") or "").casefold() != acl_doi:
                        raise ValueError("ACL Anthology paper page does not declare the requested DOI")
                else:
                    paper = journal_paper(key)
            except ValueError as exc:
                results[key] = {"status": "unresolved", "message": redact_message(exc)[:300]}
            except Exception as exc:
                results[key] = {"status": "lookup_failed", "message": redact_message(exc)[:300]}
            else:
                results[key] = _fetch_original(paper)
                if attachments:
                    if proceedings:
                        results[key].update(fetch_attachments(paper))
                    else:
                        results[key].update(journal_attachments(paper, results[key]))
            continue
        arxiv_keys.append(key)
        try:
            hit = _pinned_hit(key) if re.search(r"v[0-9]+$", key) else None
        except (OSError, ValueError, KeyError, TypeError):
            hit = None  # Malformed/stale cache data must go back through the official lookup.
        if hit:
            results[key] = _result(hit["paper"], hit)
        else:
            unresolved[key] = re.sub(r"v[0-9]+$", "", key)

    versions, unreadable = _inventory_versions(inventories, {k for k, base in unresolved.items() if k != base})
    for key, paper in versions.items():
        if paper:
            results[key] = {**_fetch_original(paper), "metadata_source": "supplied_inventory"}
            del unresolved[key]

    # Don't let a separately requested historical version answer a latest-ID lookup.
    historical_bases = {base for key, base in unresolved.items() if key != base}
    latest_also_pinned = [k for k in unresolved if k in historical_bases]
    for group in ([k for k in unresolved if k not in latest_also_pinned], latest_also_pinned):
        for offset in range(0, len(group), 50):
            batch = group[offset:offset + 50]
            try:
                rows = lookup_atom_ids(batch)
            except Exception as exc:
                recoverable = native_unavailable(exc) and "challenge verification required" not in str(exc).lower()
                for key in batch:
                    results[key] = {"status": "lookup_failed", "url": "https://arxiv.org/abs/" + key,
                                    "message": redact_message(exc)[:300]}
                    if recoverable:
                        try:
                            results[key] = _abstract_original(key)
                        except Exception as backup_error:
                            results[key]["abstract_page_error"] = redact_message(backup_error)[:300]
                continue
            for key in batch:
                field = "arxiv_id" if key == unresolved[key] else "arxiv_versioned_id"
                matches = [r for r in rows if r["identifiers"][field].lower() == key]
                if len(matches) != 1 or not matches[0]["title"] or not matches[0]["authors"]:
                    results[key] = {"status": "unresolved", "message": "No unique matching arXiv entry with title and authors"}
                    continue
                results[key] = _fetch_original(normalize(matches[0], "arxiv"))
    if attachments:
        checked_versions = {}
        for key in arxiv_keys:
            row = results[key]
            version = row.get("arxiv_versioned_id")
            if not version:
                row.update(attachments=[], attachment_status="partial",
                           attachment_error="The lookup did not confirm a specific arXiv version")
                continue
            if version not in checked_versions:
                checked_versions[version] = arxiv_attachments(version)
            row.update(checked_versions[version])
    if layout:
        for row in results.values():
            if row.get("status") == "ready" and not row.get("pdf_path"):
                row["layout_status"] = "unavailable_for_non_pdf"
            if row.get("status") == "ready" and row.get("pdf_path"):
                try:
                    row["layout_text_path"] = _layout_text(row)
                except (OSError, ValueError, RuntimeError) as exc:
                    row["layout_error"] = redact_message(exc)[:300]
    items = [{"requested": value, **results[key]} for value, key in zip(inputs, keys)]
    ready = sum(item["status"] == "ready" for item in items)
    complete = (ready == len(items) and (not layout or all(row.get("layout_text_path") for row in items))
                and all(row.get("attachment_status") != "partial" for row in items))
    return {"status": "complete" if complete else "partial" if ready else "unavailable",
            "ready": ready, "items": items, **({"unreadable_inventories": unreadable} if unreadable else {})}
