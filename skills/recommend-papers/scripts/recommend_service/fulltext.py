from __future__ import annotations

import hashlib
import copy
import os
import re
import unicodedata
import shutil
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import pymupdf as fitz
from bs4 import BeautifulSoup
from filelock import FileLock

from .credentials import openreview_settings
from .channels import channel_for_paper
from .channels.arxiv import exact_title_pdf_candidates, official_pdf_candidate as arxiv_pdf_candidate
from .channels.acm_shared import acm_pdf_content
from .channels.shared import google_docs_viewer_url
from .http import semantic_scholar_headers, bounded_request_policy, cooldown_remaining, get, receipt, create_openreview_client, openreview_retry_history, service_for, redact_message, redact_receipt
from .channels.fulltext_common import explicit_identifier_conflicts
from .metadata import clean, paper_identity
from .storage import DATA_ROOT, FULLTEXT_CACHE_ROOT, now_iso, read_json, safe_write_target, stable_hash, update_run, write_json, write_text


MIN_FULL_TEXT_CHARS = 1200
MIN_HTML_FULL_TEXT_CHARS = 4000
FULLTEXT_RESULTS_SCHEMA_VERSION = 2
_cache_publish_lock = threading.Lock()
_openreview_client_lock = threading.Lock()
_openreview_client_cache: dict[tuple[str, bool], tuple[Any, dict[str, Any]]] = {}
_channel_pdf_locks_guard = threading.Lock()
_channel_pdf_slots: dict[str, threading.BoundedSemaphore] = {}


def _openalex_params() -> dict[str, str]:
    api_key = clean(os.environ.get("OPENALEX_API_KEY"))
    return {"api_key": api_key} if api_key else {}


def _title_tokens(value: Any) -> set[str]:
    stop = {"a", "an", "and", "for", "in", "of", "on", "the", "to", "toward", "towards", "with", "via", "using"}
    normalized = re.sub(r"[\u2010-\u2015]", "-", unicodedata.normalize("NFKC", clean(value)))
    # U+00AD is a discretionary layout break, including at a PDF line wrap.
    normalized = re.sub(r"\u00ad\s*", "", normalized)
    return {token.lower() for token in re.findall(r"[A-Za-z0-9]+", normalized) if len(token) >= 2 and token.lower() not in stop}


def _title_similarity(left: Any, right: Any) -> float:
    left_tokens = _title_tokens(left)
    right_tokens = _title_tokens(right)
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / max(1, len(left_tokens | right_tokens))


def _author_family_tokens(value: Any) -> set[str]:
    names = [clean(item) for item in value] if isinstance(value, list) else re.split(r"[,;]", clean(value))
    families = set()
    for name in names:
        # Citation metadata may use "Family, Given"; PDF author lines usually do not.
        name = name.split(",", 1)[0] if "," in name else name
        name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
        parts = [part.lower() for part in re.findall(r"[A-Za-z][A-Za-z-]+", name)]
        if parts:
            families.add(parts[-1])
    return families


def _best_full_text_title(paper: dict[str, Any], text: str) -> tuple[str, float, int]:
    """Find a title-like window before the abstract and bind it to author evidence."""
    lines = []
    for raw_line in str(text or "").splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()[:240].rstrip()
        if not line or re.fullmatch(r"\d{3,4}",line):
            continue
        lower = line.lower()
        if lower.startswith(("abstract", "references", "acknowledgments", "acknowledgements")):
            break
        if lower.startswith(("keywords", "introduction")) and lines:
            break
        lines.append(line)
        if len(lines) >= 36:
            break
    if not lines:
        return "", 0.0, 0
    expected_title = clean(paper.get("title"))
    best_title = ""
    best_similarity = 0.0
    for start in range(min(10, len(lines))):
        for count in range(1, min(10, len(lines) - start) + 1):
            candidate = " ".join(lines[start:start + count])
            # PDF wrap fragments can be any length (e.g. FOUNDA- TION).
            # Also keep the unjoined variant for actual compound words.
            for variant in (candidate, re.sub(r"(?<=[A-Za-z])-\s+(?=[A-Za-z])", "", candidate)):
                variant = re.sub(r"\s+", " ", variant).strip()
                similarity = _title_similarity(expected_title, variant)
                if similarity > best_similarity:
                    best_title, best_similarity = variant, similarity
    expected_authors = _author_family_tokens(paper.get("authors"))
    byline = " ".join(lines)
    # TeX PDFs may extract a diaeresis before the vowel (R¨ugamer). The
    # publisher may spell the same name with ue, oe or ae in its metadata.
    byline = re.sub(r"¨([aouAOU])", lambda m: unicodedata.normalize("NFC", m[1] + "\u0308"), byline)
    transliterated = byline.translate(str.maketrans({"ü": "ue", "ö": "oe", "ä": "ae",
                                                     "Ü": "Ue", "Ö": "Oe", "Ä": "Ae"}))
    author_text = unicodedata.normalize("NFKD", byline + " " + transliterated).encode("ascii", "ignore").decode("ascii")
    observed_tokens = {token.lower() for token in re.findall(r"[A-Za-z][A-Za-z-]+", author_text)}
    collective_labels = {"team", "consortium", "collaboration", "group"}
    matched_authors = (expected_authors & observed_tokens) - collective_labels
    # PDF text extraction joins superscript letter affiliations to surnames.
    # Strip only an observed affiliation marker after a complete expected name.
    affiliation_letters={m.group(1).lower() for line in lines if (m:=re.match(r"^([a-z]{1,2})(?=[A-Z])",line))}
    for name in paper.get("authors") or []:
        name=" ".join(reversed(str(name).split(",",1))) if "," in str(name) else str(name)
        normalized=unicodedata.normalize("NFKD",name).encode("ascii","ignore").decode("ascii")
        words=re.findall(r"[A-Za-z][A-Za-z-]+",normalized)
        if len(words)<2:continue
        family=words[-1].lower()
        if family in collective_labels:
            if re.search(r"\b" + r"\s+".join(map(re.escape, words)) + r"\b", author_text, re.I):
                matched_authors.add(family)
            continue
        if family in matched_authors:continue
        for marker in affiliation_letters:
            pattern=r"\b"+r"\s+".join(re.escape(w) for w in words)+re.escape(marker)+r"(?=[\s,;*†∗]|$)"
            if re.search(pattern,author_text,re.I):
                matched_authors.add(family);break
    author_overlap=len(matched_authors)
    return best_title, best_similarity, author_overlap


def _identity_ok(paper: dict[str, Any], text: str) -> bool:
    if not _title_tokens(paper.get("title")):
        return False
    _, similarity, author_overlap = _best_full_text_title(paper, text)
    expected_authors = _author_family_tokens(paper.get("authors"))
    if not expected_authors:
        return similarity >= 0.92
    return (
        (similarity >= 0.82 and author_overlap >= 1)
        or (similarity >= 0.78 and author_overlap >= 2)
        or (similarity >= 0.70 and author_overlap >= 4)
    )


def _identity_validation(
    paper: dict[str, Any],
    text: str,
    attempt: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    channel = channel_for_paper(paper)
    attempt = attempt if isinstance(attempt, dict) else {}
    metadata = paper.get("metadata") or {}
    declared = metadata.get("proceedings_pdf_url") or metadata.get("pmlr_citation_pdf_url")
    if declared and (attempt.get("requested_url") != declared or attempt.get("url") != declared
                     or attempt.get("status_code") not in range(200, 300)
                     or attempt.get("kind") not in channel.fulltext.official_candidate_kinds):
        return False, {"channel": channel.id, "accepted": False, "reason": "proceedings_declared_pdf_mismatch"}
    if declared and metadata.get("pdf_crc32") and metadata["pdf_crc32"].lower() != attempt.get("verified_crc32"):
        return False, {"channel": channel.id, "accepted": False, "reason": "publisher_checksum_not_verified"}
    conflicts = explicit_identifier_conflicts(paper, text, attempt)
    if conflicts:
        return False, {"channel": channel.id, "identifier_conflicts": conflicts, "accepted": False}
    if attempt.get("kind") == "public_declared_pdf":
        return _public_candidate_identity(paper, text, attempt)
    return channel.validate_fulltext_identity(
        paper,
        text,
        attempt,
        _identity_ok(paper, text),
    )


def _body_ok(text: str, *, require_sections: bool = False) -> bool:
    if len(text) < MIN_FULL_TEXT_CHARS:
        return False
    # A channel-validated PDF may legitimately be a short paper without
    # conventional section headings. HTML/XML still needs TASTE's body signal
    # so a long landing or metadata page cannot pass as full text.
    if not require_sections:
        return True
    lowered = str(text or "").lower()
    markers = (
        "introduction", "background", "methods", "materials and methods",
        "results", "discussion", "conclusion", "references", "experiment",
        "evaluation",
    )
    marker_count = sum(marker in lowered for marker in markers)
    return len(text) >= 8000 or (len(text) >= 5000 and marker_count >= 2)


def _pdf_text(path: Path) -> str:
    document = fitz.open(path)
    try:
        return "\n\n".join(page.get_text("text") for page in document)
    finally:
        document.close()


def _identifier(paper: dict[str, Any], name: str) -> str:
    identifiers = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    return clean(identifiers.get(name) or paper.get(name))


def _title_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean(value).lower())


def _openreview_client():

    settings = openreview_settings()
    identity = (settings["username"], settings["authenticated"])
    with _openreview_client_lock:
        cached_client = _openreview_client_cache.get(identity)
        if cached_client is not None:
            return cached_client[0], {**cached_client[1], "client_reused": True}

        client = create_openreview_client()
        client_settings = {
            "authenticated": settings["authenticated"],
            "client_reused": False,
            "login_retry_history": openreview_retry_history(client),
        }
        _openreview_client_cache[identity] = (client, client_settings)
        return client, client_settings


def _authenticated_openreview_pdf(paper: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    note_id = _identifier(paper, "openreview_id")
    attempt: dict[str, Any] = {"kind": "openreview_authenticated_attachment", "openreview_id": note_id}
    if not note_id:
        return b"", {**attempt, "accepted": False, "reason": "openreview_id_missing"}
    try:
        client, settings = _openreview_client()
        attachment_fetcher = channel_for_paper(paper).fulltext.authenticated_attachment
        if attachment_fetcher is not None:
            return attachment_fetcher(paper, client)
        note=client.get_note(note_id)
        if "everyone" not in (getattr(note,"readers",None) or []):
            return b"",{**attempt,"accepted":False,"reason":"note_not_public"}
        failures = []
        for field_name in ("pdf", "originally_submitted_PDF"):
            field=(getattr(note,"content",None) or {}).get(field_name)
            if field is None or (isinstance(field,dict) and field.get("readers") is not None and "everyone" not in field["readers"]):
                failures.append({"field_name":field_name,"reason":"attachment_not_public_or_not_declared"})
                continue
            try:
                content = client.get_attachment(field_name=field_name, id=note_id)
                retry_history = openreview_retry_history(client)
            except Exception as exc:
                failures.append({
                    "field_name": field_name,
                    "error_type": type(exc).__name__,
                    "message": redact_message(exc)[:300],
                    "retry_history": list(getattr(exc, "_taste_retry_history", []) or []),
                })
                continue
            attempt.update({
                "authenticated": settings["authenticated"],
                "public_note": True,"attachment_public": True,
                "attachment_field": field_name,
                "content_length": len(content or b""),
                "retry_history": retry_history,
                "client_login_retry_history": settings.get("login_retry_history") or [],
            })
            if not content:
                failures.append({"field_name": field_name, "reason": "empty_attachment"})
                continue
            if not content.startswith(b"%PDF"):
                failures.append({"field_name": field_name, "reason": "attachment_not_pdf"})
                continue
            if failures:
                attempt["attachment_fallbacks"] = failures
            return content, attempt
        failure_text = " ".join(clean(row.get("message")) for row in failures).lower()
        reason = "authentication_failed" if any(token in failure_text for token in ("auth", "credential", "password", "401")) else "attachment_not_available"
        return b"", {**attempt, "accepted": False, "reason": reason, "attachment_fallbacks": failures}
    except Exception as exc:
        message = redact_message(exc)[:500]
        lower = message.lower()
        reason = "authentication_failed" if any(token in lower for token in ("auth", "credential", "password", "401")) else "attachment_not_available" if "404" in lower else "openreview_client_error"
        return b"", {**attempt, "accepted": False, "reason": reason, "error_type": type(exc).__name__, "message": message,
                     "retry_history":list(getattr(exc,"_taste_retry_history",[]) or [])}


def _arxiv_front_page(paper, pdf_path, audit):
    """Check a printed version even when the normal title and byline match."""
    with fitz.open(pdf_path) as doc:
        page = doc[0]
        printed = page.get_text()
        # The repository stamp includes the subject and date; a paper can also
        # mention other arXiv IDs in the text or in a footnote.
        stamps = {s.lower() for s in re.findall(
            r"(?im)^\s*arxiv:\s*([\w./-]+v[1-9]\d*)[ \t]+\[[\w.-]+\][ \t]+\d{1,2} [A-Za-z]+ \d{4}\s*$", printed)}
        if stamps and stamps != {audit["required_arxiv_versioned_id"]}:
            return {"accepted": False, "conflicting_printed_versions": sorted(stamps)}
        if audit["accepted"]:
            return {}
        blocks = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT | fitz.TEXT_INHIBIT_SPACES)["blocks"]
        lines = ["".join(span["text"] for span in line["spans"]
                         if not (span["flags"] & 1 and re.fullmatch(r"[a-z0-9,*†‡\s]+", span["text"], re.I)))
                 for block in blocks for line in block.get("lines", [])]
        if _identity_ok(paper, "\n".join(lines)):
            return {"accepted": True, "arxiv_front_page_evidence": "first_page_spans"}
        # Some authors registered a different subtitle for this same version.
        authors = _author_family_tokens(paper.get("authors"))
        title = clean((doc.metadata or {}).get("title")).casefold()
        if (stamps and authors and title == clean(paper.get("title")).casefold() and title
                and _best_full_text_title(paper, printed)[2] == len(authors)):
            return {"accepted": True, "arxiv_front_page_evidence": "stamped_pdf_title_and_byline"}
    return {}


def _pdf_identity_validation(paper, text, pdf_path, attempt):
    identity_ok, audit = _identity_validation(paper, text, attempt)
    if audit.get("exact_official_pdf_locator_match") and audit.get("official_candidate_kind_match"):
        audit.update(_arxiv_front_page(paper, pdf_path, audit))
        if audit.get("conflicting_printed_versions"):
            return False, audit
        identity_ok = audit["accepted"]
        if not identity_ok and "appendix" in text[:1200].casefold():
            from .channels.arxiv import linked_contributor_roster
            roster = linked_contributor_roster(paper, pdf_path, attempt)
            if roster is not None:
                audit["linked_contributor_roster"] = roster
                identity_ok = audit["accepted"] = roster["accepted"]
    if not identity_ok and audit.get("publisher_declared_doi_bound_pdf"):
        from .channels.journal import validate_pdf_layout
        layout=validate_pdf_layout(paper,pdf_path);audit["publisher_layout"]=layout
        if layout["accepted"]:identity_ok=True;audit["accepted"]=True
    if not identity_ok and audit.get("doi_bound_locator"):
        from .channels.journal import validate_pdf_citation_page
        citation=validate_pdf_citation_page(paper,pdf_path,attempt);audit["publisher_citation_page"]=citation
        if citation["accepted"]:identity_ok=True;audit["accepted"]=True
    return identity_ok,audit


def _validate_pdf_content(paper: dict[str, Any], content: bytes, target_dir: Path, attempt: dict[str, Any]) -> tuple[str, Path | None, dict[str, Any]]:
    if not content.startswith(b"%PDF"):
        return "", None, {**attempt, "accepted": False, "reason": "not_pdf"}
    expected=attempt.get("expected_md5")
    if expected and hashlib.md5(content).hexdigest()!=expected:
        return "", None, {**attempt,"accepted":False,"reason":"advertised_checksum_mismatch"}
    if expected:attempt["advertised_checksum_verified"]=True
    metadata = paper.get("metadata") or {}
    if metadata.get("proceedings_pdf_url") and metadata.get("pdf_crc32"):
        observed = f"{zlib.crc32(content):08x}"
        if observed != metadata["pdf_crc32"].lower():
            return "", None, {**attempt, "accepted": False, "reason": "publisher_crc32_mismatch"}
        attempt["verified_crc32"] = observed
    pdf_path = target_dir / "paper.pdf"
    pdf_path.write_bytes(content)
    try:
        text = _pdf_text(pdf_path)
        body_ok = _body_ok(text)
        identity_ok, identity_audit = _pdf_identity_validation(paper,text,pdf_path,attempt)
        attempt.update({"text_chars": len(text), "body_ok": body_ok, "identity_ok": identity_ok, "identity_audit": identity_audit})
        if body_ok and identity_ok:
            attempt["accepted"] = True
            return text, pdf_path, attempt
        attempt.update({"accepted": False, "reason": "full_text_or_identity_validation_failed"})
    except Exception as exc:
        attempt.update({"accepted": False, "reason": "pdf_parse_failed", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    pdf_path.unlink(missing_ok=True)
    return "", None, attempt


def _public_url(value: Any) -> str:
    """Candidate ingress is for public HTTPS documents, not local/authenticated URLs."""
    import ipaddress
    url = clean(value)
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise ValueError("Public full-text candidates require credential-free HTTPS URLs")
    if parsed.hostname.lower() in {"localhost", "localhost.localdomain"} or parsed.hostname.endswith(".local"):
        raise ValueError("Public full-text candidates cannot use local hosts")
    try:
        if not ipaddress.ip_address(parsed.hostname).is_global:
            raise ValueError("Public full-text candidates cannot use private addresses")
    except ValueError as exc:
        if "private addresses" in str(exc):
            raise
    if redact_message(url) != url:
        raise ValueError("Public full-text candidates cannot contain query credentials")
    return url


def _public_request_url(value: str) -> None:
    """Validate each public-ingress destination before the governed HTTP fetch.

    DNS is checked immediately before requesting; this is a public-source guard,
    not a connection-pinned network sandbox against a hostile DNS rebinding server.
    """
    import ipaddress
    import socket
    url = _public_url(value)
    host = urlparse(url).hostname
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("Public full-text candidate DNS must resolve only to public addresses")


def _public_page_binding(html: str, page_url: str, pdf_url: str, doi: str) -> bool:
    from .article_types import publisher_dois
    soup = BeautifulSoup(html, "html.parser")
    links = {urljoin(page_url, clean(node.get("content") or node.get("href")))
             for node in soup.select('meta[name="citation_pdf_url"], meta[name="eprints.document_url"], a[href]')}
    return doi in publisher_dois(soup) and pdf_url in links


def _public_pdf_candidates(paper: dict[str, Any], target_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries = (paper.get("metadata") or {}).get("public_fulltext_candidates") or []
    if not entries:
        return [], []
    if channel_for_paper(paper).id not in {"journal", "europepmc"}:
        raise ValueError("Public candidate supplementation is limited to identified journal/index papers")
    if not isinstance(entries, list) or len(entries) > 5:
        raise ValueError("Supply at most five public full-text candidates per paper")
    doi = _identifier(paper, "doi").lower()
    candidates, attempts = [], []
    for index, entry in enumerate(entries):
        attempt = {"kind": "public_fulltext_source", "accepted": False}
        try:
            if not isinstance(entry, dict) or not doi or clean(entry.get("doi")).lower() != doi:
                raise ValueError("Public candidate DOI must match the identified paper")
            pdf_url, source_url = _public_url(entry.get("url")), _public_url(entry.get("source_url"))
            attempt.update(url=source_url, requested_url=source_url)
            remaining = cooldown_remaining(service_for(source_url))
            if remaining > 0:
                attempt.update(status="skipped_persisted_cooldown", service=service_for(source_url), cooldown_remaining_seconds=remaining)
                attempts.append(attempt)
                continue
            with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=45):
                response = get(source_url, timeout=30, url_validator=_public_request_url)
            attempt.update(receipt(response))
            response.raise_for_status()
            _public_url(response.url)
            if not _public_page_binding(response.text, response.url, pdf_url, doi):
                raise ValueError("Source page must declare the matching DOI and link the exact PDF")
            version = clean(entry.get("version"))
            if version and version.casefold() not in BeautifulSoup(response.text, "html.parser").get_text(" ").casefold():
                raise ValueError("Candidate version is not declared on the public source page")
            page_path = target_dir / f"public_source_{index + 1}.html"
            page_path.write_text(response.text, encoding="utf-8")
            proof = {"doi": doi, "source_url": source_url, "resolved_source_url": response.url,
                     "pdf_url": pdf_url, "version": version or "not_declared",
                     "source_path": str(page_path), "source_sha256": _file_sha256(page_path)}
            candidates.append({"url": pdf_url, "kind": "public_declared_pdf", "public_source": proof})
            attempt.update(reason="doi_and_pdf_link_verified", public_source=proof)
        except Exception as exc:
            attempt.update(error_type=type(exc).__name__, message=redact_message(exc)[:500])
        attempts.append(attempt)
    return candidates, attempts


def _public_candidate_identity(paper: dict[str, Any], text: str, attempt: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    proof = attempt.get("public_source") or {}
    doi = _identifier(paper, "doi").lower()
    requested = clean(attempt.get("requested_url") or attempt.get("url"))
    baseline = _identity_ok(paper, text)
    source_ok = False
    try:
        source = Path(proof.get("source_path") or "")
        source_ok = bool(channel_for_paper(paper).id in {"journal", "europepmc"}
                         and doi and proof.get("doi") == doi and requested == proof.get("pdf_url")
                         and source.is_file() and _file_sha256(source) == proof.get("source_sha256")
                         and _public_page_binding(source.read_text(encoding="utf-8"), proof.get("resolved_source_url", ""), requested, doi))
        _public_url(attempt.get("url"))
    except (OSError, ValueError, TypeError):
        source_ok = False
    front = re.split(r"(?im)^\s*(?:references|bibliography)\s*$", text, maxsplit=1)[0][:16000]
    doi_match = doi in re.sub(r"\s+", "", front.lower()) if doi else False
    accepted = bool(source_ok and baseline and doi_match)
    return accepted, {"channel": channel_for_paper(paper).id, "public_source_verified": source_ok,
                      "front_matter_doi_match": doi_match, "baseline_title_author_ok": baseline,
                      "read_version": proof.get("version"), "accepted": accepted}


def _candidate_urls(paper: dict[str, Any], *, include_oa_lookups: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    owning_channel = channel_for_paper(paper)
    fallback_routes = set(owning_channel.fulltext.fallback_routes)
    candidates: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(url: Any, kind: str, **fields: Any) -> None:
        value = clean(url)
        if owning_channel.id == "icml":
            from .channels.icml import is_presentation_asset
            if is_presentation_asset(value):
                return
        if "arxiv.org" in urlparse(value).netloc.lower():
            delegated = arxiv_pdf_candidate(value)
            if delegated is None:
                return
            value = delegated["url"]
            fields.setdefault("delegated_channel", "arxiv")
            fields.setdefault("arxiv_candidate_kind", delegated["kind"])
        if value.startswith("http") and value not in seen:
            seen.add(value)
            candidates.append({"url": value, "kind": kind, **fields})

    for candidate in owning_channel.pdf_candidates(paper):
        add(
            candidate["url"],
            candidate["kind"],
            **{
                key: value
                for key, value in candidate.items()
                if key not in {"url", "kind"}
            },
        )
    if include_oa_lookups and "openaire_repository" in fallback_routes:
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        repository_urls = metadata.get("openaire_repository_urls")
        repository_urls = repository_urls if isinstance(repository_urls, list) else []
        for landing_url in repository_urls:
            landing_url = clean(landing_url)
            if not landing_url:
                continue
            try:
                with bounded_request_policy(max_attempts=2, max_wait_seconds=5.0, wall_timeout_seconds=30.0):
                    response = get(landing_url, timeout=30)
                receipts.append({"kind": "openaire_repository_landing", **receipt(response)})
                if not response.ok or "html" not in clean(response.headers.get("Content-Type")).lower():
                    continue
                soup = BeautifulSoup(response.text, "html.parser")
                for node in soup.select('meta[name="citation_pdf_url"], meta[name="eprints.document_url"], a[href]'):
                    value = clean(node.get("content") or node.get("href"))
                    if not value:
                        continue
                    resolved = urljoin(response.url, value)
                    if re.search(r"\.pdf(?:$|[?#])", resolved, re.I) or re.search(r"/bitstreams?/[^/?#]+/(?:download|content)(?:$|[?#])", resolved, re.I):
                        add(
                            resolved,
                            "openaire_repository_exact_title_pdf",
                            identity_evidence={
                                "type": "metadata_exact_identity",
                                "source_url": landing_url,
                                "title": clean(paper.get("title")),
                            },
                        )
            except Exception as exc:
                receipts.append({
                    "kind": "openaire_repository_landing",
                    "url": landing_url,
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": redact_message(exc)[:500],
                })
    openreview_id = _identifier(paper, "openreview_id")
    if (
        openreview_id
        and include_oa_lookups
        and "chatpaper_openreview" in fallback_routes
    ):
        try:
            response = get("https://chatpaper.com/search", params={"keywords": clean(paper.get("title"))}, timeout=20)
            receipts.append({"kind": "chatpaper_openreview_cache_search", **receipt(response)})
            article_ids: list[str] = []
            if response.ok:
                for match in re.finditer(r'(?:data-doc=["\']|/(?:zh-CN/)?paper/)(\d+)', response.text, flags=re.I):
                    if match.group(1) not in article_ids:
                        article_ids.append(match.group(1))
                    if len(article_ids) >= 3:
                        break
            for article_id in article_ids:
                page = get(f"https://chatpaper.com/paper/{article_id}", timeout=20)
                note_ids = set(re.findall(r"openreview\.net/(?:forum\?id=|pdf\?id=)([A-Za-z0-9_-]+)", page.text if page.ok else "", flags=re.I))
                matched = openreview_id in note_ids
                receipts.append({
                    "kind": "chatpaper_openreview_cache_page",
                    "article_id": article_id,
                    "openreview_id_match": matched,
                    "candidate_note_id_count": len(note_ids),
                    **receipt(page),
                })
                if matched:
                    add(
                        f"https://chatpaper.com/api/v1/articles/download/{article_id}",
                        "chatpaper_openreview_cached_pdf_exact_note_id",
                        identity_evidence={
                            "type": "openreview_id",
                            "openreview_id": openreview_id,
                        },
                    )
        except Exception as exc:
            receipts.append({
                "kind": "chatpaper_openreview_cache_search",
                "status": "error",
                "error_type": type(exc).__name__,
                "message": redact_message(exc)[:500],
            })
    doi = _identifier(paper, "doi")
    if doi and include_oa_lookups and "openalex_doi" in fallback_routes:
        openalex_cooldown = cooldown_remaining("openalex")
        if openalex_cooldown > 0:
            receipts.append({"kind": "openalex_lookup", "status": "skipped_cooldown", "cooldown_remaining_seconds": round(openalex_cooldown, 3)})
        else:
            try:
                with bounded_request_policy(max_attempts=2, max_wait_seconds=5.0, wall_timeout_seconds=30.0):
                    response = get(
                        f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='')}",
                        params=_openalex_params(),
                    )
                receipts.append({"kind": "openalex_lookup", **receipt(response)})
                if response.ok:
                    payload = response.json()
                    best = payload.get("best_oa_location") if isinstance(payload.get("best_oa_location"), dict) else {}
                    primary = payload.get("primary_location") if isinstance(payload.get("primary_location"), dict) else {}
                    evidence = {"type": "doi", "doi": doi}
                    add(best.get("pdf_url"), "openalex_best_oa_pdf", identity_evidence=evidence)
                    add(primary.get("pdf_url"), "openalex_primary_pdf", identity_evidence=evidence)
            except Exception as exc:
                receipts.append({"kind": "openalex_lookup", "status": "error", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    if doi and include_oa_lookups and "unpaywall_doi" in fallback_routes:
        email = clean(os.environ.get("UNPAYWALL_EMAIL") or os.environ.get("RECOMMEND_PAPERS_CONTACT_EMAIL"))
        if email:
            unpaywall_cooldown = cooldown_remaining("unpaywall")
            if unpaywall_cooldown > 0:
                receipts.append({"kind": "unpaywall_lookup", "status": "skipped_cooldown", "cooldown_remaining_seconds": round(unpaywall_cooldown, 3)})
            else:
                try:
                    with bounded_request_policy(max_attempts=2, max_wait_seconds=5.0, wall_timeout_seconds=30.0):
                        response = get(f"https://api.unpaywall.org/v2/{quote(doi, safe='')}", params={"email": email})
                    receipts.append({"kind": "unpaywall_lookup", **receipt(response)})
                    if response.ok:
                        payload = response.json()
                        best = payload.get("best_oa_location") if isinstance(payload.get("best_oa_location"), dict) else {}
                        add(
                            best.get("url_for_pdf"),
                            "unpaywall_pdf",
                            identity_evidence={"type": "doi", "doi": doi},
                        )
                except Exception as exc:
                    receipts.append({"kind": "unpaywall_lookup", "status": "error", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    title = clean(paper.get("title"))
    if include_oa_lookups and title and "semantic_scholar_title" in fallback_routes:
        semantic_cooldown = cooldown_remaining("semantic_scholar")
        if semantic_cooldown > 0:
            receipts.append({"kind": "semantic_scholar_title_lookup", "status": "skipped_cooldown", "cooldown_remaining_seconds": round(semantic_cooldown, 3)})
        else:
            try:
                with bounded_request_policy(max_attempts=2, max_wait_seconds=5.0, wall_timeout_seconds=30.0):
                    response = get(
                        "https://api.semanticscholar.org/graph/v1/paper/search",
                        params={"query": title, "limit": 5, "fields": "title,authors,openAccessPdf,externalIds"},
                        headers=semantic_scholar_headers(),
                        timeout=30,
                    )
                receipts.append({"kind": "semantic_scholar_title_lookup", **receipt(response)})
                if response.ok:
                    for item in response.json().get("data") or []:
                        if _title_key(item.get("title")) != _title_key(title):
                            continue
                        authors = [
                            clean(author.get("name"))
                            for author in item.get("authors") or []
                            if isinstance(author, dict) and clean(author.get("name"))
                        ]
                        if _author_family_tokens(paper.get("authors")) and not (
                            _author_family_tokens(paper.get("authors"))
                            & _author_family_tokens(authors)
                        ):
                            continue
                        external = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
                        observed_doi = clean(external.get("DOI")).lower()
                        if doi and observed_doi and doi.lower() != observed_doi:
                            continue
                        evidence = {
                            "type": "title_authors",
                            "title": clean(item.get("title")),
                            "authors": authors,
                            "doi": observed_doi,
                        }
                        oa = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
                        oa_url = clean(oa.get("url"))
                        if "arxiv.org" in urlparse(oa_url).netloc.lower():
                            candidate = arxiv_pdf_candidate(oa_url)
                            if candidate:
                                add(
                                    candidate["url"],
                                    "semantic_scholar_arxiv_pdf",
                                    delegated_channel="arxiv",
                                    arxiv_candidate_kind=candidate["kind"],
                                    identity_evidence=evidence,
                                )
                        else:
                            add(oa_url, "semantic_scholar_exact_title_pdf", identity_evidence=evidence)
                        candidate = arxiv_pdf_candidate(external.get("ArXiv"))
                        if candidate:
                            add(
                                candidate["url"],
                                "semantic_scholar_arxiv_pdf",
                                delegated_channel="arxiv",
                                arxiv_candidate_kind=candidate["kind"],
                                identity_evidence=evidence,
                            )
                        break
            except Exception as exc:
                receipts.append({"kind": "semantic_scholar_title_lookup", "status": "error", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    if include_oa_lookups and title and "hal_title" in fallback_routes:
        hal_cooldown = cooldown_remaining("hal")
        if hal_cooldown > 0:
            receipts.append({"kind": "hal_title_lookup", "status": "skipped_cooldown", "cooldown_remaining_seconds": round(hal_cooldown, 3)})
        else:
            try:
                with bounded_request_policy(max_attempts=2, max_wait_seconds=5.0, wall_timeout_seconds=30.0):
                    response = get(
                        "https://api.archives-ouvertes.fr/search/",
                        params={
                            "q": f'title_t:"{title}"',
                            "fl": "title_s,fileMain_s,authFullName_s,doiId_s",
                            "rows": 5,
                            "wt": "json",
                        },
                        timeout=30,
                    )
                receipts.append({"kind": "hal_title_lookup", **receipt(response)})
                if response.ok:
                    for item in ((response.json().get("response") or {}).get("docs") or []):
                        candidate_title = item.get("title_s")
                        if isinstance(candidate_title, list):
                            candidate_title = candidate_title[0] if candidate_title else ""
                        if _title_key(candidate_title) != _title_key(title):
                            continue
                        authors = item.get("authFullName_s")
                        authors = authors if isinstance(authors, list) else [authors] if clean(authors) else []
                        if _author_family_tokens(paper.get("authors")) and not (
                            _author_family_tokens(paper.get("authors"))
                            & _author_family_tokens(authors)
                        ):
                            continue
                        observed_doi = item.get("doiId_s")
                        observed_doi = observed_doi[0] if isinstance(observed_doi, list) and observed_doi else observed_doi
                        observed_doi = clean(observed_doi).lower()
                        if doi and observed_doi and doi.lower() != observed_doi:
                            continue
                        file_url = item.get("fileMain_s")
                        if isinstance(file_url, list):
                            file_url = file_url[0] if file_url else ""
                        add(
                            file_url,
                            "hal_exact_title_pdf",
                            identity_evidence={
                                "type": "title_authors",
                                "title": clean(candidate_title),
                                "authors": authors,
                                "doi": observed_doi,
                            },
                        )
                        break
            except Exception as exc:
                receipts.append({"kind": "hal_title_lookup", "status": "error", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    if include_oa_lookups and title and "arxiv_title" in fallback_routes:
        delegated, arxiv_receipts = exact_title_pdf_candidates(paper)
        receipts.extend(arxiv_receipts)
        for candidate in delegated:
            add(
                candidate["url"],
                candidate["kind"],
                **{
                    key: value
                    for key, value in candidate.items()
                    if key not in {"url", "kind"}
                },
            )
    return candidates, receipts


def _download_pdf(paper: dict[str, Any], target_dir: Path, *, before_oa_lookup=None) -> tuple[str, Path | None, list[dict[str, Any]]]:
    # Derive and try supplied/official locators before making any optional OA
    # index request.  A slow or rate-limited discovery service must not delay a
    # PDF that is already available from the conference.
    candidates, attempts = _candidate_urls(paper, include_oa_lookups=False)
    metadata = paper.get("metadata") or {}
    declared = metadata.get("proceedings_pdf_url") or metadata.get("pmlr_citation_pdf_url")
    if (
        not declared and _identifier(paper, "openreview_id")
        and channel_for_paper(paper).allows_fulltext_fallback(
            "openreview_authenticated"
        )
    ):
        content, attempt = _authenticated_openreview_pdf(paper)
        attempt["identity_evidence"] = {
            "type": "openreview_id",
            "openreview_id": _identifier(paper, "openreview_id"),
        }
        if content:
            text, pdf_path, attempt = _validate_pdf_content(paper, content, target_dir, attempt)
            attempts.append(attempt)
            if text:
                return text, pdf_path, attempts
        else:
            attempts.append(attempt)
    attempted_urls: set[str] = set()
    attempted_acm_sources: set[str] = set()

    def try_candidates(items: list[dict[str, Any]]) -> tuple[str, Path | None]:
        for candidate in items:
            url = candidate["url"]
            if url in attempted_urls:
                continue
            viewer_source = clean(candidate.get("viewer_source_pdf_url"))
            parsed_url = urlparse(url)
            acm_source = viewer_source or (
                url
                if parsed_url.netloc.lower() == "dl.acm.org"
                and parsed_url.path.lower().startswith("/doi/pdf/")
                else ""
            )
            if acm_source and acm_source in attempted_acm_sources:
                attempted_urls.add(url)
                continue
            attempted_urls.add(url)
            if acm_source:
                attempted_acm_sources.add(acm_source)
            attempt: dict[str, Any] = {
                **candidate,
                "requested_url": url,
                "url": url,
            }
            service = service_for(url)
            remaining = cooldown_remaining(service)
            if remaining > 0 and not acm_source:
                attempt.update({
                    "accepted": False,
                    "status": "skipped_persisted_cooldown",
                    "service": service,
                    "cooldown_remaining_seconds": round(remaining, 3),
                })
                attempts.append(attempt)
                continue
            try:
                if acm_source:
                    content, resolution = acm_pdf_content(acm_source, timeout=45)
                    attempt["acm_resolution"] = resolution
                    if resolution.get("viewer_resolution") is not None:
                        attempt["viewer_resolution"] = resolution["viewer_resolution"]
                    if not content:
                        for key in ("status_code", "error_type", "message", "retry_history"):
                            if resolution.get(key) is not None:
                                attempt[key] = resolution[key]
                        attempt.update({"accepted": False, "reason": "acm_pdf_unavailable"})
                else:
                    response = get(url, timeout=min(120, max(1, int(candidate.get("timeout_seconds", 45)))),
                                   **({"url_validator": _public_request_url} if candidate.get("kind") == "public_declared_pdf" else {}))
                    attempt.update(receipt(response))
                    content = response.content
                    if not response.ok:
                        attempt["accepted"] = False
                        if response.status_code == 403 and "openreview.net" in url:
                            attempt["reason"] = "challenge_403"
                    elif not content.startswith(b"%PDF"):
                        attempt.update({"accepted": False, "reason": "not_pdf"})
                if content and content.startswith(b"%PDF"):
                    if acm_source:
                        attempted_urls.add(google_docs_viewer_url(acm_source))
                    text, pdf_path, attempt = _validate_pdf_content(paper, content, target_dir, attempt)
                    if text:
                        attempts.append(attempt)
                        return text, pdf_path
            except Exception as exc:
                attempt.update({"accepted": False, "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
            attempts.append(attempt)
        return "", None

    if declared:
        candidates = [candidate for candidate in candidates if candidate["url"] == declared]
    text, pdf_path = try_candidates(candidates)
    if text or declared:
        return text, pdf_path, attempts

    public_candidates, public_attempts = _public_pdf_candidates(paper, target_dir)
    attempts.extend(public_attempts)
    text, pdf_path = try_candidates(public_candidates)
    if text:
        return text, pdf_path, attempts

    if before_oa_lookup:
        text, pdf_path, extra = before_oa_lookup()
        attempts.extend(extra)
        if text or any(item.get("stop_acquisition") for item in extra):
            return text, pdf_path, attempts

    fallback_candidates, lookup_receipts = _candidate_urls(paper, include_oa_lookups=True)
    attempts.extend(lookup_receipts)
    text, pdf_path = try_candidates(fallback_candidates)
    if text:
        return text, pdf_path, attempts
    return "", None, attempts


def _html_route_allowed(paper: dict[str, Any], url: str) -> tuple[bool, str]:
    return channel_for_paper(paper).html_route_allowed(paper, url)


def _html_text(paper: dict[str, Any], url: str) -> tuple[str, dict[str, Any]]:
    kind = f"{channel_for_paper(paper).id}_official_html"
    allowed, reason = _html_route_allowed(paper, url)
    if not allowed:
        return "", {
            "kind": kind,
            "requested_url": url,
            "url": url,
            "accepted": False,
            "reason": reason,
        }
    response = get(url, timeout=30)
    result = {"kind": kind, "requested_url": url, **receipt(response)}
    if not response.ok or "html" not in str(response.headers.get("Content-Type") or "").lower():
        return "", {**result, "accepted": False}
    allowed, reason = _html_route_allowed(paper, response.url)
    if not allowed:
        return "", {**result, "accepted": False, "reason": reason}
    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
        tag.decompose()
    article = soup.find("article") or soup.find("main") or soup.body
    text = "\n".join(line.strip() for line in (article.get_text("\n") if article else "").splitlines() if line.strip())
    body_ok = (
        len(text) >= MIN_HTML_FULL_TEXT_CHARS
        and _body_ok(text, require_sections=True)
    )
    result.update({"text_chars": len(text), "body_ok": body_ok, "accepted": body_ok})
    return text if result["accepted"] else "", result


def _pmc_xml(paper: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    doi = _identifier(paper, "doi")
    known_pmcid = _identifier(paper, "pmcid")
    if not doi and not known_pmcid:
        return "", []
    remaining = cooldown_remaining("europepmc")
    if remaining > 0:
        return "", [{"kind": "europepmc", "status": "skipped_cooldown", "cooldown_remaining_seconds": round(remaining, 3)}]
    attempts = []
    try:
        results = [{"pmcid": known_pmcid}] if known_pmcid else []
        if not results:
            response = get("https://www.ebi.ac.uk/europepmc/webservices/rest/search", params={"query": f'DOI:"{doi}"', "format": "json", "pageSize": 5})
            attempts.append({"kind": "europepmc_search", **receipt(response)})
            if not response.ok:
                return "", attempts
            data = response.json()
            if "errCode" in data or "error" in data:
                raise RuntimeError("Europe PMC returned an application error during DOI lookup")
            results = [item for item in ((data.get("resultList") or {}).get("result") or []) if clean(item.get("doi")).lower() == doi.lower()]
        for item in results:
            pmcid = clean(item.get("pmcid"))
            if not re.fullmatch(r"PMC\d+", pmcid):
                continue
            xml_response = get(f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML")
            attempt = {"kind": "europepmc_fulltext_xml", "pmcid": pmcid, **receipt(xml_response)}
            if xml_response.ok:
                root = ET.fromstring(xml_response.content)
                body = root.find("body")
                article_meta = root.find("./front/article-meta")
                article_ids = {}
                if article_meta is not None:
                    for node in article_meta.findall("article-id"):
                        key, value = node.get("pub-id-type"), clean(node.text)
                        if key in {"pmc", "pmcid"}:
                            article_ids["pmcid"] = value if value.upper().startswith("PMC") else f"PMC{value}"
                        elif key == "doi":
                            article_ids["doi"] = value.lower()
                attempt.update({"has_article_body": body is not None and bool(clean(" ".join(body.itertext()))), "article_identifiers": article_ids})
                if not attempt["has_article_body"]:
                    attempts.append({**attempt, "accepted": False, "reason": "JATS has no article body"})
                    continue
                title_node = root.find("./front/article-meta/title-group/article-title")
                title = clean(" ".join(title_node.itertext())) if title_node is not None else ""
                names = [clean(" ".join(node.itertext())) for node in root.findall("./front/article-meta/contrib-group/contrib/name")]
                text = "\n".join([title, "; ".join(names), *[clean(value) for value in root.itertext() if clean(value)]])
                identity_ok, identity_audit = _identity_validation(paper, text, attempt)
                body_ok = _body_ok(text, require_sections=True)
                attempt.update({"text_chars": len(text), "body_ok": body_ok, "identity_ok": identity_ok, "identity_audit": identity_audit})
                if body_ok and identity_ok:
                    # Attachments can be named only in XML attributes. Keep them out of the body check.
                    assets = []
                    for element in root.iter():
                        if element.tag in {"graphic", "inline-graphic", "media", "supplementary-material", "inline-supplementary-material"}:
                            href = element.get("{http://www.w3.org/1999/xlink}href")
                            if href:
                                assets.append(href)
                    text += "\nSource XML: " + xml_response.url
                    # Preserve the source's online/print labels and the precision actually supplied.
                    dates = [ET.tostring(node, encoding="unicode").strip() for node in root.findall("./front/article-meta/pub-date")]
                    if dates:
                        text += "\nPublication dates (original XML):\n" + "\n".join(dates)
                    if assets:
                        text += "\nReferenced files:\n" + "\n".join(dict.fromkeys(assets))
                    attempt["text_chars"] = len(text)
                    attempt["accepted"] = True
                    attempts.append(attempt)
                    return text, attempts
            attempt["accepted"] = False
            attempts.append(attempt)
    except Exception as exc:
        attempts.append({"kind": "europepmc", "status": "error", "error_type": type(exc).__name__, "message": redact_message(exc)[:500]})
    return "", attempts


def _acquire_with_bounded_requests(paper: dict[str, Any], work_dir: Path) -> dict[str, Any]:
    work_dir = safe_write_target(work_dir)
    downloads = work_dir / "downloads"
    extracted = work_dir / "extracted"
    downloads.mkdir(parents=True, exist_ok=True)
    extracted.mkdir(parents=True, exist_ok=True)
    text, pdf_path, pdf_attempts = _download_pdf(paper, downloads)
    text_kind = "pdf" if text else ""
    html_attempts = []
    xml_attempts = []
    if not text:
        html_kind = f"{channel_for_paper(paper).id}_official_html"
        for url in (clean(paper.get("url")),):
            if not url.startswith("http"):
                continue
            service = "acm" if re.search(r"doi\.org/10\.1145(?:/|%2f)", url, re.I) else service_for(url)
            remaining = cooldown_remaining(service)
            if remaining > 0:
                html_attempts.append({
                    "kind": html_kind,
                    "url": url,
                    "accepted": False,
                    "status": "skipped_persisted_cooldown",
                    "service": service,
                    "cooldown_remaining_seconds": round(remaining, 3),
                })
                continue
            try:
                candidate, attempt = _html_text(paper, url)
            except Exception as exc:
                candidate, attempt = "", {"kind": html_kind, "requested_url": url, "url": url, "accepted": False, "error_type": type(exc).__name__, "message": redact_message(exc)[:500]}
            html_attempts.append(attempt)
            identity_ok, identity_audit = _identity_validation(paper, candidate, attempt) if candidate else (False, {})
            attempt["identity_ok"] = identity_ok
            attempt["identity_audit"] = identity_audit
            if candidate and identity_ok:
                text, text_kind = candidate, "html"
                break
    if not text and channel_for_paper(paper).fulltext.allow_pmc_xml:
        candidate, xml_attempts = _pmc_xml(paper)
        if candidate:
            text, text_kind = candidate, "xml"
    accepted_attempt = next((
        item
        for group in (pdf_attempts, html_attempts, xml_attempts)
        for item in group
        if isinstance(item, dict) and item.get("accepted") is True
    ), {})
    if text and text_kind == "pdf" and pdf_path:
        identity_ok, identity_audit = _pdf_identity_validation(paper, text, pdf_path, accepted_attempt)
    else:
        identity_ok, identity_audit = _identity_validation(paper, text, accepted_attempt) if text else (False, {})
    full_text_available = bool(
        text
        and _body_ok(text, require_sections=text_kind != "pdf")
        and identity_ok
    )
    text_path: Path | None = None
    if full_text_available:
        text_path = extracted / ("full_text.txt" if text_kind == "pdf" else f"full_text_{text_kind}.txt")
        write_text(text_path, text.rstrip() + "\n")
    transient = _transient_acquisition(pdf_attempts, html_attempts, xml_attempts,
                                      [(paper.get("metadata") or {}).get("publisher_pdf_links") or {}])
    return {
        "schema_version": channel_for_paper(paper).fulltext_schema,
        "channel": channel_for_paper(paper).id,
        "fulltext_cache_identity": channel_for_paper(paper).fulltext_identity(paper),
        "identity": paper_identity(paper),
        "paper": paper,
        "status": "ready" if full_text_available else "temporarily_unavailable" if transient["retryable_after_cooldown"] else "unavailable",
        "full_text_available": full_text_available,
        "availability_scope": "acquired_document" if full_text_available else "attempted_routes_only",
        "failure_kind": "" if full_text_available else transient["failure_kind"],
        **({
            "retryable_after_cooldown": True,
            "cooldown_services": transient["cooldown_services"],
            "temporary_failure_reasons": transient["reasons"],
        } if not full_text_available and transient["retryable_after_cooldown"] else {}),
        "text_kind": text_kind if full_text_available else "",
        "text_chars": len(text) if full_text_available else 0,
        "identity_audit": identity_audit if full_text_available else {},
        "text_path": str(text_path) if text_path else "",
        "pdf_path": str(pdf_path) if pdf_path and pdf_path.is_file() else "",
        "attempts": redact_receipt({"pdf": pdf_attempts, "html": html_attempts, "xml": xml_attempts}),
        "completed_at": now_iso(),
    }


def acquire(paper: dict[str, Any], work_dir: Path) -> dict[str, Any]:
    """Acquire one paper without allowing a server cooldown to pin a worker indefinitely."""
    try:
        channel_for_paper(paper)
    except KeyError as exc:
        raise ValueError("Paper does not identify a registered full-text channel") from exc
    try:
        wait_budget = max(0.0, float(os.environ.get("RECOMMEND_PAPERS_FULLTEXT_RETRY_AFTER_WAIT_CAP_SECONDS", "120") or 120))
    except ValueError:
        wait_budget = 120.0
    try:
        wall_budget = max(30.0, float(os.environ.get("RECOMMEND_PAPERS_FULLTEXT_REQUEST_WALL_BUDGET_SECONDS", "600") or 600))
    except ValueError:
        wall_budget = 600.0
    with bounded_request_policy(max_attempts=3, max_wait_seconds=wait_budget, wall_timeout_seconds=wall_budget):
        return _acquire_with_bounded_requests(paper, work_dir)


def _transient_acquisition(*groups: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify throttling/challenge failures without calling a paper absent."""
    services: set[str] = set()
    challenged_services: set[str] = set()
    reasons: set[str] = set()

    def inspect(item: Any, inherited_openreview: bool = False) -> None:
        if isinstance(item, list):
            for child in item:
                inspect(child, inherited_openreview)
            return
        if not isinstance(item, dict):
            return
        url = clean(item.get("url"))
        kind = clean(item.get("kind")).lower()
        reason = clean(item.get("reason") or item.get("status")).lower()
        error_type = clean(item.get("error_type")).lower()
        message = clean(item.get("message")).lower()
        status_code = int(item.get("status_code") or 0)
        is_openreview = inherited_openreview or "openreview" in kind or "openreview.net" in url
        detected_service = ""
        for known in ("openreview", "arxiv", "biorxiv", "openalex", "semantic_scholar", "hal", "europepmc", "unpaywall", "acm"):
            if known in kind:
                detected_service = known
                break
        if is_openreview:
            detected_service = "openreview"
        elif url:
            detected_service = service_for(url)
        retry_rows = item.get("retry_history") if isinstance(item.get("retry_history"), list) else []
        retry_codes = {int(row.get("status_code") or 0) for row in retry_rows if isinstance(row, dict)}
        if status_code == 429 or 429 in retry_codes or "rate" in reason and "limit" in reason:
            services.add(detected_service)
            reasons.add("http_429_rate_limited")
        if status_code in {408, 500, 502, 503, 504} or retry_codes & {408, 500, 502, 503, 504}:
            services.add(detected_service)
            reasons.add("transient_http_error")
        challenge = "challenge" in reason or "challenge verification required" in message
        if challenge:
            challenged_services.add(detected_service)
            reasons.add("openreview_403_challenge" if is_openreview else "http_access_challenge")
        elif status_code == 403 or reason == "http_403":
            reasons.add("http_403_access_refused")
        if reason in {"skipped_cooldown", "skipped_persisted_cooldown", "service_cooldown_active", "openreview_service_cooldown_active"} or clean(item.get("status")) == "skipped_persisted_cooldown":
            services.add(detected_service)
            reasons.add("service_cooldown_active")
        if error_type and any(token in error_type for token in ("timeout", "connection", "network", "proxy", "chunkedencoding", "incompleteread", "contentdecoding")):
            services.add(detected_service)
            reasons.add("transient_network_error")
        if error_type == "servicerequestdeferred" or "request deferred" in message or "cooldown" in message and "deferred" in message:
            services.add(detected_service)
            reasons.add("service_cooldown_active")
        for value in item.values():
            if isinstance(value, (dict, list)):
                inspect(value, is_openreview)

    for group in groups:
        inspect(group)
    services.difference_update(challenged_services | {""})
    retryable = bool(services)
    failure_kind = ("verification_required" if challenged_services else "access_required" if "http_403_access_refused" in reasons
                    else "transport_error" if retryable else "not_obtained")
    return {
        # A permission/verification refusal is not repaired by waiting and
        # repeating the same paper. Keep those gaps out of automatic requeue.
        "retryable_after_cooldown": retryable,
        "cooldown_services": sorted(services),
        "reasons": sorted(reasons),
        "failure_kind": failure_kind,
    }


def cache_key(paper: dict[str, Any]) -> str:
    channel = channel_for_paper(paper)
    identity = {
        "schema": channel.fulltext_schema,
        "identity": channel.fulltext_identity(paper),
    }
    if preferred := _preferred_pmc_version(paper):
        identity["preferred_pmc_version"] = preferred
    return stable_hash(identity)


def _preferred_pmc_version(paper: dict[str, Any]) -> tuple | None:
    versions = (paper.get("metadata") or {}).get("pmc_cloud", {}).get("versions", [])
    candidates = [v for v in versions if v.get("pdf_url")]
    if not candidates:
        return None
    preferred = min(candidates, key=lambda v: (bool(v.get("is_manuscript")), -int(v["version"])))
    return (preferred.get("pmcid"), int(preferred["version"]), preferred.get("is_manuscript"))


def _cache_channel(paper: dict[str, Any]) -> str:
    return channel_for_paper(paper).id


def cache_directory(paper: dict[str, Any]) -> Path:
    return FULLTEXT_CACHE_ROOT / _cache_channel(paper) / cache_key(paper)


def _channel_pdf_slot(paper: dict[str, Any]) -> threading.BoundedSemaphore:
    channel = channel_for_paper(paper)
    channel_id = channel.id
    capacity = max(1, int(channel.pdf_workers))
    with _channel_pdf_locks_guard:
        slot = _channel_pdf_slots.get(channel_id)
        if slot is None:
            slot = threading.BoundedSemaphore(capacity)
            _channel_pdf_slots[channel_id] = slot
        return slot


def _cache_aliases(paper: dict[str, Any]) -> list[str]:
    return channel_for_paper(paper).fulltext_aliases(paper)


def _alias_path(alias: str) -> Path:
    match = re.match(r"^channel:([a-z0-9._-]+)\|", alias)
    if not match:
        raise ValueError("Full-text alias is missing its channel namespace")
    channel = match.group(1)
    digest = stable_hash({"alias": alias})
    return FULLTEXT_CACHE_ROOT / channel / ".aliases" / digest[:2] / f"{digest}.json"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _cache_identity_matches(paper: dict[str, Any], cached_paper: dict[str, Any]) -> bool:
    channel = channel_for_paper(paper)
    try:
        cached_channel = channel_for_paper(cached_paper)
    except KeyError:
        return False
    if channel.id != cached_channel.id:
        return False
    preferred = _preferred_pmc_version(paper)
    if preferred and preferred != _preferred_pmc_version(cached_paper):
        return False
    return channel.fulltext_cache_matches(paper, cached_paper)


def _payload_files_valid(
    paper: dict[str, Any],
    payload: dict[str, Any],
    *,
    allowed_roots: list[Path],
) -> bool:
    channel = channel_for_paper(paper)
    if (
        payload.get("schema_version") != channel.fulltext_schema
        or clean(payload.get("channel")) != channel.id
        or payload.get("full_text_available") is not True
    ):
        return False
    cached_paper = payload.get("paper") if isinstance(payload.get("paper"), dict) else {}
    if not cached_paper or not _cache_identity_matches(paper, cached_paper):
        return False
    text_path = Path(clean(payload.get("text_path"))).expanduser()
    if (
        not text_path.is_file()
        or not any(_is_within(text_path, root) for root in allowed_roots)
        or text_path.stat().st_size < MIN_FULL_TEXT_CHARS
    ):
        return False
    try:
        text = text_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    accepted_attempt = next((
        item
        for group in (payload.get("attempts") or {}).values()
        if isinstance(group, list)
        for item in group
        if isinstance(item, dict) and item.get("accepted") is True
    ), {}) if isinstance(payload.get("attempts"), dict) else {}
    if accepted_attempt.get("kind") == "public_declared_pdf":
        source_path = Path(clean((accepted_attempt.get("public_source") or {}).get("source_path"))).expanduser()
        if not source_path.is_file() or not any(_is_within(source_path, root) for root in allowed_roots):
            return False
    if not _body_ok(
        text,
        require_sections=clean(payload.get("text_kind")).lower() in {"html", "xml", "full_text_xml"},
    ):
        return False
    expected_text_hash = clean(payload.get("text_sha256"))
    if not expected_text_hash or _file_sha256(text_path) != expected_text_hash:
        return False
    pdf_value = clean(payload.get("pdf_path"))
    if pdf_value:
        pdf_path = Path(pdf_value).expanduser()
        expected_pdf_hash = clean(payload.get("pdf_sha256"))
        if (
            not pdf_path.is_file()
            or not any(_is_within(pdf_path, root) for root in allowed_roots)
            or not expected_pdf_hash
            or _file_sha256(pdf_path) != expected_pdf_hash
        ):
            return False
        try:identity_ok,_=_pdf_identity_validation(paper,text,pdf_path,accepted_attempt)
        except (ValueError,RuntimeError,OSError):return False
    else:identity_ok,_=_identity_validation(paper,text,accepted_attempt)
    return identity_ok


def _cached_from_directory(paper: dict[str, Any], directory: Path) -> dict[str, Any] | None:
    channel_root = FULLTEXT_CACHE_ROOT / _cache_channel(paper)
    if directory.resolve(strict=False).parent != channel_root.resolve(strict=False):
        return None
    manifest = directory / "acquisition.json"
    payload = read_json(manifest, {})
    if not isinstance(payload, dict) or not _payload_files_valid(paper, payload, allowed_roots=[directory]):
        return None
    payload["cache_status"] = "hit"
    return payload


def cached(paper: dict[str, Any]) -> dict[str, Any] | None:
    direct = _cached_from_directory(paper, cache_directory(paper))
    if direct:
        return direct
    for alias in _cache_aliases(paper):
        mapping = read_json(_alias_path(alias), {})
        cache_dir = Path(clean(mapping.get("cache_dir"))).expanduser() if isinstance(mapping, dict) else Path()
        channel_root = FULLTEXT_CACHE_ROOT / _cache_channel(paper)
        if (
            isinstance(mapping, dict)
            and clean(mapping.get("alias")) == alias
            and str(cache_dir) != "."
            and cache_dir.resolve(strict=False).parent == channel_root.resolve(strict=False)
        ):
            hit = _cached_from_directory(paper, cache_dir)
            if hit:
                hit["cache_alias"] = alias
                return hit
    return None


def _rewrite_root(value: Any, source: Path, destination: Path) -> Any:
    if isinstance(value, dict):
        return {key: _rewrite_root(item, source, destination) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_root(item, source, destination) for item in value]
    if isinstance(value, str):
        if os.path.isabs(value):
            candidate = Path(value).expanduser().resolve(strict=False)
            try:
                relative = candidate.relative_to(source.resolve(strict=False))
                return str(destination.resolve(strict=False) / relative)
            except ValueError:
                pass
    return value


def publish_cache(
    paper: dict[str, Any],
    work_dir: Path,
    result: dict[str, Any],
    *,
    _discover_existing: bool = True,
) -> dict[str, Any]:
    if result.get("full_text_available") is not True:
        return result
    destination = safe_write_target(cache_directory(paper))
    lock_path = safe_write_target(
        DATA_ROOT / "state" / "fulltext-publish-locks"
        / _cache_channel(paper) / f"{destination.name}.lock"
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _cache_publish_lock:
        with FileLock(str(lock_path)):
            existing = (
                cached(paper)
                if _discover_existing
                else _cached_from_directory(paper, destination)
            )
            if existing:
                return existing
            source_text = Path(clean(result.get("text_path"))).expanduser()
            if not source_text.is_file():
                raise RuntimeError("Validated full text disappeared before cache publication")
            result = {**result, "text_sha256": _file_sha256(source_text)}
            source_pdf = Path(clean(result.get("pdf_path"))).expanduser()
            if clean(result.get("pdf_path")) and source_pdf.is_file():
                result["pdf_sha256"] = _file_sha256(source_pdf)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = Path(tempfile.mkdtemp(prefix=destination.name + ".", dir=destination.parent))
            try:
                for child in work_dir.iterdir():
                    target = temporary / child.name
                    shutil.copytree(child, target) if child.is_dir() else shutil.copy2(child, target)
                cached_result = _rewrite_root(result, work_dir, destination)
                replaced = None
                if destination.exists() or destination.is_symlink():
                    replaced_root = safe_write_target(destination.parent / ".replaced" / destination.name)
                    replaced_root.mkdir(parents=True, exist_ok=True)
                    replaced = replaced_root / f"{time.time_ns()}.invalid-cache"
                    cached_result["replaced_invalid_cache_path"] = str(replaced)
                write_json(temporary / "acquisition.json", cached_result)
                if replaced is not None:
                    os.replace(destination, replaced)
                try:
                    os.replace(temporary, destination)
                except OSError:
                    if replaced is not None and not destination.exists() and not destination.is_symlink():
                        os.replace(replaced, destination)
                    raise
                for alias in channel_for_paper(paper).fulltext_aliases(paper):
                    write_json(_alias_path(alias), {
                        "alias": alias,
                        "cache_dir": str(destination),
                        "updated_at": now_iso(),
                    })
                cached_result["cache_status"] = "miss_published"
                return cached_result
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)


def acquire_many(papers: list[dict[str, Any]], run_dir: Path, workers: int) -> dict[str, Any]:
    run_dir = safe_write_target(run_dir)
    for index, paper in enumerate(papers, 1):
        try:
            channel_for_paper(paper)
        except KeyError as exc:
            raise ValueError(
                f"Paper {index} does not identify a registered full-text channel"
            ) from exc
    input_dir = run_dir / "papers"
    input_dir.mkdir(parents=True, exist_ok=True)
    update_run(run_dir, stage="fulltext_acquisition", counts={"requested": len(papers), "completed": 0, "ready": 0})

    def current_view(result: dict[str, Any], paper: dict[str, Any]) -> dict[str, Any]:
        """Refresh research metadata without rewriting the cached document's provenance."""
        result = copy.deepcopy(result)
        if isinstance(result.get("paper"), dict):
            result.setdefault("document_paper", copy.deepcopy(result["paper"]))
        result["paper"] = copy.deepcopy(paper)
        return result

    def one(pair: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        index, paper = pair
        identity = paper_identity(paper)
        paper_dir = input_dir / f"{index:04d}"
        receipt_path = paper_dir / "acquisition.json"
        resolver = channel_for_paper(paper).fulltext.resolve_paper
        if resolver is not None:
            try:
                original=paper;paper = resolver(paper)
                # A verified missing DOI enriches a title-based record. Keep its
                # frozen run identity while the full-text cache uses the DOI.
                old_ids=original.get('identifiers') or {};new_ids=paper.get('identifiers') or {}
                conflict=any(new_ids.get(k) and new_ids[k]!=v for k,v in old_ids.items() if v)
                enriched=bool(not old_ids.get('doi') and new_ids.get('doi') and channel_for_paper(original).id==channel_for_paper(paper).id
                    and any(a.get('source')=='crossref_exact_identity' and a.get('accepted') is True and a.get('doi')==new_ids['doi']
                            for a in paper.get('metadata',{}).get('indexed_enrichment',[])))
                if conflict or (paper_identity(paper) != identity and not enriched):
                    raise ValueError("Full-text source resolution changed the requested paper identity")
            except Exception as exc:
                result = {"index": index, "identity": identity, "paper": paper, "status": "error", "full_text_available": False,
                          "error_type": type(exc).__name__, "message": redact_message(exc)[:500], "completed_at": now_iso()}
                write_json(receipt_path, result)
                return result
        prior = read_json(receipt_path, {})
        if (
            isinstance(prior, dict)
            and _payload_files_valid(
                paper,
                prior,
                allowed_roots=[
                    paper_dir,
                    FULLTEXT_CACHE_ROOT / _cache_channel(paper),
                ],
            )
        ):
            prior = current_view(prior, paper)
            prior["index"] = index
            prior["identity"] = identity
            prior["cache_status"] = "run_resume"
            return prior
        hit = cached(paper)
        if hit:
            hit = current_view(hit, paper)
            hit["index"] = index
            hit["identity"] = identity
            write_json(receipt_path, hit)
            return hit
        paper_dir.mkdir(parents=True, exist_ok=True)
        try:
            with _channel_pdf_slot(paper):
                result = acquire(paper, paper_dir)
                result = publish_cache(paper, paper_dir, result)
        except Exception as exc:
            result = {
                "schema_version": channel_for_paper(paper).fulltext_schema,
                "channel": channel_for_paper(paper).id,
                "fulltext_cache_identity": channel_for_paper(paper).fulltext_identity(paper),
                "identity": identity,
                "paper": paper,
                "status": "error",
                "full_text_available": False,
                "error_type": type(exc).__name__,
                "message": redact_message(exc)[:1000],
                "completed_at": now_iso(),
                "cache_status": "miss",
            }
        result = current_view(result, paper)
        result["index"] = index
        result["identity"] = identity
        write_json(receipt_path, result)
        return result

    results: list[dict[str, Any]] = []
    worker_count = max(1, min(16, int(workers or 1), len(papers)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {pool.submit(one, pair): pair[0] for pair in enumerate(papers, 1)}
        for future in as_completed(futures):
            results.append(future.result())
            ready = sum(item.get("full_text_available") is True for item in results)
            update_run(run_dir, stage="fulltext_acquisition", counts={"requested": len(papers), "completed": len(results), "ready": ready})
    results.sort(key=lambda item: int(item["index"]))

    # Recover transient requests once, starting with services already ready.
    # One long service cooldown must not suppress unrelated recoverable papers.
    retryable = [item for item in results if item.get("full_text_available") is not True and item.get("retryable_after_cooldown") is True]
    recovery = {"eligible_count": len(retryable), "attempted_count": 0, "recovered_count": 0, "worker_count": 1, "waited_seconds": 0.0}
    if retryable:
        services = sorted({service for item in retryable for service in item.get("cooldown_services") or []})
        try:
            wait_cap = max(0.0, float(os.environ.get("RECOMMEND_PAPERS_COOLDOWN_REQUEUE_WAIT_CAP_SECONDS", "30") or 30))
        except (TypeError, ValueError):
            wait_cap = 30.0
        recovery.update({"services": services, "wait_cap_seconds": wait_cap, "skipped_indices": []})
        by_index = {int(item["index"]): item for item in results}
        pending = list(retryable)
        while pending:
            remaining, index, initial = min(
                (min((cooldown_remaining(s) for s in item.get("cooldown_services") or []), default=0.0), int(item["index"]), item)
                for item in pending
            )
            if remaining > max(0, wait_cap - recovery["waited_seconds"]):
                recovery["skipped_indices"] = [int(item["index"]) for item in pending]
                recovery["skipped_reason"] = "remaining_cooldowns_exceed_shared_wait_budget"
                break
            if remaining > 0:
                pause = min(remaining, 60.0)
                time.sleep(pause)
                recovery["waited_seconds"] += pause
                continue  # Another process can extend the cooldown while waiting.
            pending.remove(initial)
            # HTTP retries during this repair must not add a second long wait.
            with bounded_request_policy(max_attempts=1, max_wait_seconds=5, wall_timeout_seconds=600):
                retried = one((index, papers[index - 1]))
            recovery["attempted_count"] += 1
            retried["cooldown_requeue"] = {"attempted": True, "initial_status": initial.get("status"), "initial_reasons": initial.get("temporary_failure_reasons") or []}
            if retried.get("full_text_available") is True:
                recovery["recovered_count"] += 1
            by_index[index] = retried
        recovery["waited_seconds"] = round(recovery["waited_seconds"], 3)
        results = [by_index[index] for index in sorted(by_index)]
    ready = sum(item.get("full_text_available") is True for item in results)
    payload = {
        "schema_version": FULLTEXT_RESULTS_SCHEMA_VERSION,
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "status": "complete" if ready == len(results) else "complete_with_gaps",
        "requested_count": len(results),
        "full_text_ready_count": ready,
        "worker_count": worker_count,
        "channel_concurrency_policy": "independent_service_slots",
        "cooldown_requeue": recovery,
        "items": results,
        "completed_at": now_iso(),
    }
    return payload


def _front_abstract_agreement(paper: dict[str, Any], text: str) -> tuple[int, float, float]:
    """Compare the indexed abstract only against PDF front matter."""
    parts=re.split(r"(?im)^\s*abstract\s*$",text,maxsplit=1)
    front=re.split(r"(?im)^\s*(?:\d+\s+)?introduction\s*$",parts[1],maxsplit=1)[0][:12000] if len(parts)==2 else ""
    def tokens(value):
        value=re.sub(r"(?<=\w)-\s*\n\s*(?=\w)","",str(value or ""))
        return set(re.findall(r"\b\w+\b",unicodedata.normalize("NFKC",value).casefold()))
    expected=tokens(paper.get("abstract"));observed=tokens(front)
    return len(expected),len(expected & observed)/max(1,len(expected)),len(expected & observed)/max(1,len(expected | observed))
