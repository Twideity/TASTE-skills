from __future__ import annotations

"""TASTE-derived ACM-family title-pool and exact-identity enrichment engine.

KDD, SIGIR, CIKM, and WWW use its ACM catalog path. Its exact-identity
enrichment utility is also reusable by another production adapter when an
official pre-proceedings catalog has a real abstract gap.
"""

import hashlib
import copy
import html
import json
import os
import re
import sqlite3
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Callable
from urllib.parse import quote, unquote, urljoin, urlparse

from bs4 import BeautifulSoup
import pymupdf as fitz
from filelock import FileLock

from .arxiv import (
    CHANNEL as ARXIV_CHANNEL,
    exact_title_match as arxiv_exact_title_match,
    exact_title_matches as arxiv_exact_title_matches,
)
from .runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError, abstract_is_available_or_verified, abstract_is_real, finish, set_track, worker_count
from .shared import google_docs_viewer_pdf, google_docs_viewer_url
from ..http import semantic_scholar_headers, ServiceRequestDeferred, bounded_request_policy, cooldown_remaining, get, post, receipt
from ..storage import WORK_ROOT, DATA_ROOT, METADATA_CACHE_ROOT, read_json, write_json

# Some official conference-program PDFs contain thousands of interactive
# Screen annotations.  MuPDF can still extract their text correctly, but emits
# one native stderr diagnostic per annotation.  Keep those non-actionable
# diagnostics out of normal skill output; Python exceptions and our explicit
# PDF/content validation remain active.
fitz.TOOLS.mupdf_display_errors(False)
fitz.TOOLS.mupdf_display_warnings(False)


def clean(value: Any) -> str:
    return " ".join(html.unescape(str(value or "")).split())


def title_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean(value).lower())


def _author_family_tokens(value: Any) -> set[str]:
    if isinstance(value, dict):
        for key in ("display_name", "name", "fullName", "creatorName"):
            if clean(value.get(key)):
                return _author_family_tokens(value.get(key))
        author = value.get("author")
        return _author_family_tokens(author) if author else set()
    if isinstance(value, list):
        return set().union(*(_author_family_tokens(item) for item in value)) if value else set()
    tokens = re.findall(r"[a-z][a-z'-]+", clean(value).split(",", 1)[0].lower())
    return {tokens[-1]} if tokens else set()


def _author_family_counts(value: Any) -> dict[str, int]:
    """Return normalized surname counts for title-variant identity checks."""
    if isinstance(value, dict):
        for key in ("display_name", "name", "fullName", "creatorName"):
            if clean(value.get(key)):
                return _author_family_counts(value.get(key))
        author = value.get("author")
        return _author_family_counts(author) if author else {}
    if isinstance(value, list):
        counts: dict[str, int] = {}
        for item in value:
            for surname, count in _author_family_counts(item).items():
                counts[surname] = counts.get(surname, 0) + count
        return counts
    text = unicodedata.normalize("NFKD", clean(value).split(",", 1)[0]).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+\d{1,4}$", "", text)
    tokens = re.findall(r"[a-z][a-z'-]+", text.lower())
    return {tokens[-1]: 1} if tokens else {}


def _same_paper_candidate(
    row: dict[str, Any],
    *,
    title: Any,
    authors: Any = None,
    doi: Any = "",
) -> bool:
    if title_key(title) != title_key(row.get("title")):
        return False
    expected_doi = clean((row.get("identifiers") or {}).get("doi")).lower()
    candidate_doi = clean(doi).lower().removeprefix("https://doi.org/")
    if expected_doi and candidate_doi:
        return expected_doi == candidate_doi
    expected_authors = _author_family_tokens(row.get("authors"))
    candidate_authors = _author_family_tokens(authors)
    return bool(expected_authors and candidate_authors and expected_authors & candidate_authors)


def _complete_author_names_match(left,right):
    """One-to-one full-name comparison, insensitive to surname order."""
    def tokens(name):
        text=unicodedata.normalize("NFKD",clean(name)).encode("ascii","ignore").decode("ascii")
        return set(re.findall(r"[a-z]+",text.lower()))
    left=[tokens(x) for x in left or []];right=[tokens(x) for x in right or []]
    if not left or len(left)!=len(right) or any(len(x)<2 for x in left+right):return False
    used=set()
    for expected in left:
        matches=[i for i,observed in enumerate(right) if i not in used and
                 (expected==observed or (expected<=observed or observed<=expected) and len(expected^observed)<=1)]
        if len(matches)!=1:return False
        used.add(matches[0])
    return len(used)==len(right)


def _crossref_enrich(row, *, allow_title_variants=False, complete_author_min_similarity=0.84, complete_author_only_min_count=0):
    """Fill missing DOI/authors from the free registration API with exact identity."""
    ids=row.setdefault("identifiers",{})
    expected=clean(ids.get("doi")).lower()
    if expected and row.get("authors"):return
    attempts=row.setdefault("metadata",{}).setdefault("indexed_enrichment",[])
    try:
        with bounded_request_policy(max_attempts=2,max_wait_seconds=10,wall_timeout_seconds=45):
            response=get("https://api.crossref.org/works/"+quote(expected,safe="") if expected else "https://api.crossref.org/works",
                         params=None if expected else {"query.title":clean(row.get("title")),"rows":5},timeout=40)
        attempt={"source":"crossref_exact_identity",**receipt(response)};attempts.append(attempt)
        response.raise_for_status();message=response.json().get("message") or {}
        candidates=[message] if expected else message.get("items") or []
        def select(items):
            matches=[]
            for item in items:
                title=clean(BeautifulSoup((item.get("title") or [""])[0],"html.parser").get_text(" ",strip=True))
                doi=clean(item.get("DOI")).lower()
                authors=[clean(f"{a.get('given','')} {a.get('family','')}") for a in item.get("author") or []]
                if not doi.startswith("10.1145/"):continue
                exact_title=title_key(title)==title_key(row.get("title"))
                event=item.get("event") or {};acronym=re.sub(r"[^A-Z0-9]+","",clean(event.get("acronym")).upper())
                venue=re.sub(r"[^A-Z0-9]+","",clean(row.get("venue")).upper());year=int(row.get("year") or 0)
                dates=(event.get("start") or item.get("published") or {}).get("date-parts") or []
                venue_year=bool(year and acronym in {venue+str(year%100),venue+str(year)}
                                and dates and dates[0] and int(dates[0][0])==year)
                similarity=SequenceMatcher(None,title_key(row.get("title")),title_key(title)).ratio()
                full_authors=_complete_author_names_match(row.get("authors"),authors)
                names=_author_family_counts(row.get("authors"));observed_names=_author_family_counts(authors)
                family_multiset=bool(sum(names.values())>=2 and names==observed_names)
                title_gate=similarity>=(complete_author_min_similarity if allow_title_variants else 0.84)
                author_only=bool(allow_title_variants and complete_author_only_min_count
                                 and len(authors)>=complete_author_only_min_count and full_authors)
                variant=bool(not exact_title and not expected and venue_year and
                             ((title_gate and (full_authors or family_multiset)) or author_only))
                if not exact_title and not variant:continue
                if expected:valid=doi==expected and exact_title
                elif variant:valid=True
                elif row.get("authors"):valid=_same_paper_candidate(row,title=title,authors=authors,doi=doi) or (venue_year and full_authors)
                else:valid=venue_year
                if valid:matches.append((item,doi,authors,title,variant,similarity))
            return matches
        matches=select(candidates)
        if not matches and not expected and allow_title_variants and len(row.get("authors") or [])>=3:
            with bounded_request_policy(max_attempts=2,max_wait_seconds=10,wall_timeout_seconds=45):
                response=get("https://api.crossref.org/works",params={
                    "query.bibliographic":f"{row['venue']} {row['year']}",
                    "query.author":" ".join(row["authors"][:3]),"rows":10,
                    "filter":f"prefix:10.1145,type:proceedings-article,from-pub-date:{row['year']}-01-01,until-pub-date:{row['year']}-12-31"},timeout=40)
            attempts.append({"source":"crossref_complete_author_search",**receipt(response)})
            response.raise_for_status();matches=select(response.json().get("message",{}).get("items") or [])
        if len(matches)!=1:
            attempt["accepted"]=False;attempt["matching_candidates"]=len(matches);return
        item,doi,authors,title,variant,similarity=matches[0]
        ids["doi"]=doi
        if variant:
            row["metadata"]["official_title_variant_match"]={
                "source":"crossref_registered_title","official_title":row["title"],"registered_title":title,
                "identity_gate":"unique_candidate_complete_author_multiset_same_conference_year",
                "title_similarity":similarity,"doi":doi}
        if not row.get("authors"):row["authors"]=authors
        if not row.get("pdf_url"):row["pdf_url"]=f"https://dl.acm.org/doi/pdf/{doi}"
        abstract=clean(BeautifulSoup(item.get("abstract") or "","html.parser").get_text(" ",strip=True))
        if not abstract_is_real(row.get("abstract")) and abstract_is_real(abstract):row["abstract"]=abstract
        attempt.update(accepted=True,doi=doi)
    except Exception as exc:
        attempts.append({"source":"crossref_exact_identity","error":str(exc)[:300]})

def resolve_acm_paper(paper):
    """Resolve missing publication identifiers even when the abstract is cached."""
    paper=copy.deepcopy(paper)
    metadata=paper.setdefault("metadata",{})
    if metadata.get("official_program_source"):
        title=re.sub(r"^P\d+\s*[·.-]\s*","",clean(paper.get("title")),flags=re.I)
        if title!=paper.get("title"):
            metadata["original_program_title"]=paper["title"];paper["title"]=title
    if not clean((paper.get("identifiers") or {}).get("doi")):
        _crossref_enrich(paper)
    return paper


def _openalex_params(params: dict[str, Any] | None = None) -> dict[str, Any]:
    values = dict(params or {})
    api_key = clean(os.environ.get("OPENALEX_API_KEY"))
    if api_key:
        values["api_key"] = api_key
    return values


def _openaire_headers() -> dict[str, str]:
    token = clean(os.environ.get("OPENAIRE_ACCESS_TOKEN"))
    return {"Authorization": f"Bearer {token}"} if token else {}


def stable_id(prefix: str, value: str) -> str:
    return f"{prefix}:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:24]}"


def looks_like_title(value: str) -> bool:
    text = clean(value)
    return len(text) >= 8 and len(text.split()) >= 2 and text.lower() not in {
        "view paper", "view details", "paper details", "download pdf", "abstract", "title tbd"
    }


def _response(url: str, *, timeout: int = 60):
    response = get(url, timeout=timeout, headers={
        "User-Agent": "Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    response.raise_for_status()
    return response


def _meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        node = soup.find("meta", attrs={"name": name}) or soup.find("meta", attrs={"property": name})
        if node and clean(node.get("content")):
            return clean(node.get("content"))
    return ""


def _abstract_from_soup(soup: BeautifulSoup) -> str:
    # Generic description/og:description fields are commonly bibliographic
    # snippets (author + venue + year), not abstracts.  Likewise, wildcard
    # abstract selectors can match hidden correction-form help.  Only accept
    # fields whose semantics or exact DOM role identify real abstract text.
    value = _meta(soup, "citation_abstract")
    if value and len(value) >= 80:
        return re.sub(r"^abstract\s*[:—-]?\s*", "", value, flags=re.I)
    selectors = (
        "#abstract", ".abstract", ".abstractInFull", ".paper-abstract", "section.abstract", "div.abstract",
        "div[itemprop='description']",
    )
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            text = clean(node.get_text(" ", strip=True))
            text = re.sub(r"^abstract\s*[:—-]?\s*", "", text, flags=re.I)
            if len(text) >= 80:
                return text
    return ""


def acm_pdf_content(
    source_pdf_url: Any,
    *,
    timeout: int = 90,
) -> tuple[bytes, dict[str, Any]]:
    """Resolve one ACM PDF through the sole direct-then-viewer path."""
    source_url = clean(source_pdf_url)
    result: dict[str, Any] = {"source_pdf_url": source_url}
    parsed = urlparse(source_url)
    if (
        not source_url
        or parsed.netloc.lower() != "dl.acm.org"
        or not parsed.path.lower().startswith("/doi/pdf/")
    ):
        return b"", {**result, "status": "invalid_acm_pdf_url"}

    remaining = cooldown_remaining("acm")
    if remaining > 0:
        result.update({
            "status": "direct_skipped_cooldown",
            "direct_receipt": {
                "status": "skipped_persisted_cooldown",
                "service": "acm",
                "url": source_url,
                "cooldown_remaining_seconds": round(remaining, 3),
            },
        })
    else:
        try:
            response = get(
                source_url,
                timeout=timeout,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)",
                    "Accept": "application/pdf,*/*;q=0.8",
                },
            )
            direct_receipt = receipt(response)
            result.update(direct_receipt)
            result["direct_receipt"] = direct_receipt
            if response.ok and response.content.startswith(b"%PDF"):
                return response.content, {**result, "status": "direct_pdf"}
            result["status"] = "direct_not_pdf"
        except Exception as exc:
            result.update({
                "status": "direct_error",
                "error_type": type(exc).__name__,
                "message": str(exc)[:500],
                "retry_history": list(getattr(exc, "_taste_retry_history", []) or []),
            })

    content, viewer_result = google_docs_viewer_pdf(source_url, timeout=timeout)
    result["viewer_resolution"] = viewer_result
    if content and content.startswith(b"%PDF"):
        return content, {**result, "status": "viewer_pdf"}
    result["status"] = "viewer_not_pdf"
    return b"", result


def _acm_pdf_front_text(content: bytes) -> str:
    if not content.startswith(b"%PDF"):
        return ""
    document = fitz.open(stream=content, filetype="pdf")
    try:
        return "\n".join(page.get_text("text") for page in list(document)[:3])
    finally:
        document.close()


def _acm_pdf_abstract(content: bytes) -> str:
    text = _acm_pdf_front_text(content)
    match = re.search(
        r"\bAbstract\b\s*[:—-]?\s*(.{80,8000}?)(?=\n\s*(?:(?:\*|∗)?\s*Corresponding author|This work is licensed|1\.?\s+Introduction|Keywords?|Index Terms|CCS Concepts|ACM Reference Format)\b)",
        text,
        re.I | re.S,
    )
    if not match:
        return ""
    abstract = re.sub(r"([A-Za-z])-\s+([a-z])", r"\1\2", match.group(1))
    abstract = clean(abstract)
    return abstract if abstract_is_real(abstract) else ""


def _acm_pdf_identity(
    row: dict[str, Any],
    source_pdf_url: Any,
    content: bytes,
) -> tuple[bool, dict[str, Any]]:
    text = _acm_pdf_front_text(content)
    expected_doi = clean((row.get("identifiers") or {}).get("doi")).lower()
    parsed = urlparse(clean(source_pdf_url))
    source_doi = (
        unquote(parsed.path.split("/doi/pdf/", 1)[1]).strip("/").lower()
        if "/doi/pdf/" in parsed.path.lower()
        else ""
    )
    expected_title = title_key(row.get("title"))
    front_title = title_key(text[:12000])
    title_match = bool(expected_title and expected_title in front_title)
    title_variant_match = False
    variant = row.get("metadata", {}).get("official_title_variant_match") if isinstance(row.get("metadata"), dict) else None
    registered_title = clean(variant.get("registered_title")) if isinstance(variant, dict) else ""
    if not title_match and registered_title:
        title_variant_match = title_key(registered_title) in front_title
        title_match = title_variant_match
    expected_authors = _author_family_tokens(row.get("authors"))
    observed_tokens = set(re.findall(r"[a-z][a-z'-]+", text[:12000].lower()))
    author_overlap = len(expected_authors & observed_tokens)
    doi_locator_match = bool(
        expected_doi
        and parsed.netloc.lower() == "dl.acm.org"
        and source_doi == expected_doi
    )
    accepted = bool(doi_locator_match and title_match and expected_authors and author_overlap)
    return accepted, {
        "doi_locator_match": doi_locator_match,
        "title_match": title_match,
        "title_variant_match": title_variant_match,
        "title_match_kind": "registered_variant" if title_variant_match else "official_title",
        "author_family_overlap": author_overlap,
        "accepted": accepted,
    }


def _official_pdf_abstract(row: dict[str, Any]) -> str:
    pdf_url = clean(row.get("pdf_url"))
    if not pdf_url:
        return ""
    parsed = urlparse(pdf_url)
    if parsed.netloc.lower() == "dl.acm.org" and parsed.path.lower().startswith("/doi/pdf/"):
        content, resolution = acm_pdf_content(pdf_url)
        row.setdefault("metadata", {})["pdf_abstract_receipt"] = resolution
        identity_ok, identity_audit = _acm_pdf_identity(row, pdf_url, content)
        row["metadata"]["pdf_abstract_identity"] = identity_audit
        return _acm_pdf_abstract(content) if identity_ok else ""
    try:
        response = get(pdf_url, timeout=90, headers={"User-Agent": "Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)"})
        row.setdefault("metadata", {})["pdf_abstract_receipt"] = receipt(response)
        if not response.ok or not response.content.startswith(b"%PDF"):
            return ""
        document = fitz.open(stream=response.content, filetype="pdf")
        try:
            text = "\n".join(page.get_text("text") for page in list(document)[:3])
        finally:
            document.close()
        match = re.search(
            r"\bAbstract\b\s*[:—-]?\s*(.{80,8000}?)(?=\n\s*(?:1\.?\s+Introduction|I\.?\s+Introduction|Introduction|Keywords?|Index Terms|CCS Concepts)\b)",
            text, re.I | re.S,
        )
        return clean(match.group(1)) if match else ""
    except Exception as exc:
        row.setdefault("metadata", {})["pdf_abstract_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return ""


def _openalex_abstract(index: Any) -> str:
    if not isinstance(index, dict):
        return ""
    positions: list[tuple[int, str]] = []
    for word, offsets in index.items():
        if isinstance(offsets, list):
            positions.extend((int(offset), str(word)) for offset in offsets if isinstance(offset, int))
    return clean(" ".join(word for _, word in sorted(positions)))


def _try_acm_pdf_abstract(row: dict[str, Any]) -> bool:
    identifiers = row.setdefault("identifiers", {})
    doi = clean(identifiers.get("doi"))
    attempts = row.setdefault("metadata", {}).setdefault("indexed_enrichment", [])
    if not doi:
        return False
    source_pdf_url = f"https://dl.acm.org/doi/pdf/{doi}"
    content, resolution = acm_pdf_content(source_pdf_url)
    identity_ok, identity_audit = _acm_pdf_identity(row, source_pdf_url, content)
    pdf_attempt = {
        "source": "acm_dl_pdf",
        **resolution,
        "identity_audit": identity_audit,
    }
    attempts.append(pdf_attempt)
    abstract = _acm_pdf_abstract(content) if identity_ok else ""
    if abstract:
        row["abstract"] = abstract
        row["pdf_url"] = resolution.get("url") or f"https://dl.acm.org/doi/pdf/{doi}"
        return True
    front_text = _acm_pdf_front_text(content) if identity_ok else ""
    if (
        len(front_text) >= 500
        and not re.search(r"(?:^|\n)\s*Abstract\s*(?:\n|[:—-])", front_text, re.I)
    ):
        pdf_attempt["official_abstract_absence_candidate"] = True
    return False


def _try_www_acm_translated_detail(row: dict[str, Any]) -> str:
    doi = clean((row.get("identifiers") or {}).get("doi")).lower()
    if not doi.startswith("10.1145/") or abstract_is_real(row.get("abstract")):
        return "skipped"
    source = "acm_official_detail_via_google_translate"
    attempts = row.setdefault("metadata", {}).setdefault("indexed_enrichment", [])
    official_url = f"https://dl.acm.org/doi/{doi}"
    translated_url = (
        f"https://dl-acm-org.translate.goog/doi/{doi}"
        "?_x_tr_sl=auto&_x_tr_tl=en&_x_tr_hl=en"
    )
    try:
        response = get(translated_url, timeout=60)
        soup = BeautifulSoup(response.text, "html.parser")
        base = soup.find("base", href=True)
        base_url = clean(base.get("href") if base else "").rstrip("/")
        page_title = clean(soup.title.get_text(" ", strip=True) if soup.title else "")
        attempt = {"source": source, **receipt(response)}
        attempts.append(attempt)
        if (
            response.status_code == 404
            and base_url == official_url
            and page_title.lower().startswith("acm error: 404")
        ):
            attempt["status"] = "official_not_found"
            row["metadata"]["www_acm_detail_status"] = "official_not_found"
            return "official_not_found"
        if not response.ok or base_url != official_url:
            attempt["status"] = "unresolved_response"
            return "unresolved"
        identifier = soup.find(
            "meta",
            attrs={
                "name": re.compile(r"^dc\.Identifier$", re.I),
                "scheme": re.compile(r"^doi$", re.I),
            },
        )
        page_doi = clean(identifier.get("content") if identifier else "").lower()
        title_node = soup.select_one("h1[property='name']")
        page_title = clean(title_node.get_text(" ", strip=True) if title_node else "")
        page_authors = [
            clean(node.get_text(" ", strip=True))
            for node in soup.select("span[property='author'][typeof='Person'][role='listitem']")
            if clean(node.get_text(" ", strip=True))
        ]
        expected_authors = _author_family_tokens(row.get("authors"))
        if (
            page_doi != doi
            or title_key(page_title) != title_key(row.get("title"))
            or not expected_authors
            or not (expected_authors & _author_family_tokens(page_authors))
        ):
            attempt["status"] = "identity_mismatch"
            return "unresolved"
        abstract = _abstract_from_soup(soup)
        if not abstract_is_real(abstract):
            attempt["status"] = "invalid_or_missing_abstract"
            attempt["identity_gate"] = "exact_doi_title_and_author_overlap"
            return "unresolved"
        row["abstract"] = abstract
        row["metadata"]["abstract_source"] = source
        attempt.update({
            "status": "abstract_extracted",
            "identity_gate": "exact_doi_title_and_author_overlap",
        })
        return "abstract_extracted"
    except Exception as exc:
        attempts.append({"source": source, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
        return "unresolved"


def _mark_www_abstract_unavailable(row: dict[str, Any]) -> bool:
    if abstract_is_real(row.get("abstract")):
        return False
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    attempts = metadata.get("indexed_enrichment") if isinstance(metadata.get("indexed_enrichment"), list) else []
    pdf_evidence = next((
        item for item in reversed(attempts)
        if isinstance(item, dict)
        and item.get("source") == "acm_dl_pdf"
        and item.get("official_abstract_absence_candidate") is True
        and isinstance(item.get("identity_audit"), dict)
        and item["identity_audit"].get("accepted") is True
    ), None)
    detail_evidence = next((
        item for item in reversed(attempts)
        if isinstance(item, dict)
        and item.get("source") == "acm_official_detail_via_google_translate"
        and item.get("status") == "invalid_or_missing_abstract"
        and item.get("identity_gate") == "exact_doi_title_and_author_overlap"
    ), None)
    doi = clean((row.get("identifiers") or {}).get("doi")).lower()
    if not doi.startswith("10.1145/") or pdf_evidence is None or detail_evidence is None:
        return False
    metadata["abstract_unavailable_verified"] = True
    metadata["abstract_unavailable_evidence"] = {
        "source": "acm_official_pdf_and_detail",
        "doi": doi,
        "identity_verified": True,
        "official_source_checked": True,
        "official_pdf_no_abstract_heading": True,
        "official_detail_no_abstract": True,
    }
    return True


def _indexed_enrich_once(row: dict[str, Any], *, allow_remote_arxiv: bool = True) -> dict[str, Any]:
    identifiers = row.setdefault("identifiers", {})
    doi = clean(identifiers.get("doi"))
    attempts = row.setdefault("metadata", {}).setdefault("indexed_enrichment", [])
    if not abstract_is_real(row.get("abstract")) and clean(row.get("pdf_url")):
        abstract = _official_pdf_abstract(row)
        attempts.append({"source": "indexed_oa_pdf_for_acm", "status": "abstract_extracted" if abstract_is_real(abstract) else "no_abstract_extracted"})
        if abstract_is_real(abstract):
            row["abstract"] = abstract
    if doi and not abstract_is_real(row.get("abstract")) and cooldown_remaining("openalex") <= 0:
        try:
            response = get(f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='')}", params=_openalex_params(), timeout=45)
            attempts.append({"source": "openalex_doi_for_acm", **receipt(response)})
            if response.ok:
                payload = response.json()
                row["abstract"] = _openalex_abstract(payload.get("abstract_inverted_index"))
                best = payload.get("best_oa_location") if isinstance(payload.get("best_oa_location"), dict) else {}
                row["pdf_url"] = clean(row.get("pdf_url")) or clean(best.get("pdf_url"))
        except Exception as exc:
            attempts.append({"source": "openalex_doi_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")) and cooldown_remaining("openalex") <= 0:
        try:
            response = get(
                "https://api.openalex.org/works",
                params=_openalex_params({"search": clean(row.get("title")), "per-page": 5, "select": "display_name,doi,abstract_inverted_index,best_oa_location,authorships"}),
                timeout=45,
            )
            attempts.append({"source": "openalex_title_for_acm", **receipt(response)})
            if response.ok:
                for work in (response.json().get("results") or []):
                    if _same_paper_candidate(
                        row,
                        title=work.get("display_name"),
                        authors=work.get("authorships"),
                        doi=work.get("doi"),
                    ):
                        row["abstract"] = _openalex_abstract(work.get("abstract_inverted_index"))
                        best = work.get("best_oa_location") if isinstance(work.get("best_oa_location"), dict) else {}
                        row["pdf_url"] = clean(row.get("pdf_url")) or clean(best.get("pdf_url"))
                        break
        except Exception as exc:
            attempts.append({"source": "openalex_title_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")) and cooldown_remaining("semantic_scholar") <= 0:
        try:
            key = f"DOI:{doi}" if doi else f"CorpusID:{quote(clean(row.get('title')), safe='')}"
            if doi:
                response = get(
                    f"https://api.semanticscholar.org/graph/v1/paper/{quote(key, safe=':')}",
                    params={"fields": "title,abstract,openAccessPdf"},
                    headers=semantic_scholar_headers(),
                    timeout=45,
                )
                attempts.append({"source": "semantic_scholar_doi_for_acm", **receipt(response)})
                if response.ok:
                    payload = response.json()
                    row["abstract"] = clean(payload.get("abstract"))
                    oa = payload.get("openAccessPdf") if isinstance(payload.get("openAccessPdf"), dict) else {}
                    row["pdf_url"] = clean(row.get("pdf_url")) or clean(oa.get("url"))
        except Exception as exc:
            attempts.append({"source": "semantic_scholar_doi_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")) and cooldown_remaining("semantic_scholar") <= 0:
        try:
            response = get(
                "https://api.semanticscholar.org/graph/v1/paper/search",
                params={"query": clean(row.get("title")), "limit": 5, "fields": "title,abstract,authors,openAccessPdf,externalIds"},
                headers=semantic_scholar_headers(),
                timeout=45,
            )
            attempts.append({"source": "semantic_scholar_title_for_acm", **receipt(response)})
            if response.ok:
                for item in response.json().get("data") or []:
                    external = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
                    if _same_paper_candidate(
                        row,
                        title=item.get("title"),
                        authors=item.get("authors"),
                        doi=external.get("DOI"),
                    ):
                        row["abstract"] = clean(item.get("abstract"))
                        oa = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
                        row["pdf_url"] = clean(row.get("pdf_url")) or clean(oa.get("url"))
                        break
        except Exception as exc:
            attempts.append({"source": "semantic_scholar_title_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")) and cooldown_remaining("openreview") <= 0:
        try:
            response = get(
                "https://api2.openreview.net/notes/search",
                params={"term": clean(row.get("title")).rstrip("."), "content": "title", "limit": 10},
                timeout=30,
            )
            attempts.append({"source": "openreview_exact_title_for_acm", **receipt(response)})
            if response.ok:
                for note in response.json().get("notes") or []:
                    content = note.get("content") if isinstance(note, dict) and isinstance(note.get("content"), dict) else {}
                    value = lambda item: item.get("value") if isinstance(item, dict) and "value" in item else item
                    abstract = clean(value(content.get("abstract")))
                    candidate_doi = clean(value(content.get("doi"))).lower()
                    if (
                        not abstract_is_real(abstract)
                        or not _same_paper_candidate(
                            row,
                            title=value(content.get("title")),
                            authors=value(content.get("authors")),
                            doi=candidate_doi,
                        )
                    ):
                        continue
                    row["abstract"] = abstract
                    note_id = clean(note.get("id"))
                    if note_id:
                        row["pdf_url"] = clean(row.get("pdf_url")) or f"https://openreview.net/pdf?id={note_id}"
                    break
        except Exception as exc:
            attempts.append({"source": "openreview_exact_title_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")):
        try:
            response = get("https://api.archives-ouvertes.fr/search/", params={"q": f'title_t:\"{clean(row.get("title"))}\"', "fl": "title_s,abstract_s,doiId_s,authFullName_s,fileMain_s,uri_s", "rows": 5, "wt": "json"}, timeout=45)
            attempts.append({"source": "hal_title_for_acm", **receipt(response)})
            if response.ok:
                for item in ((response.json().get("response") or {}).get("docs") or []):
                    candidate_title = item.get("title_s")
                    if isinstance(candidate_title, list):
                        candidate_title = candidate_title[0] if candidate_title else ""
                    candidate_doi = item.get("doiId_s")
                    if isinstance(candidate_doi, list):
                        candidate_doi = candidate_doi[0] if candidate_doi else ""
                    if not _same_paper_candidate(
                        row,
                        title=candidate_title,
                        authors=item.get("authFullName_s"),
                        doi=candidate_doi,
                    ):
                        continue
                    abstract = item.get("abstract_s")
                    if isinstance(abstract, list):
                        abstract = abstract[0] if abstract else ""
                    row["abstract"] = clean(abstract)
                    file_url = item.get("fileMain_s")
                    if isinstance(file_url, list):
                        file_url = file_url[0] if file_url else ""
                    row["pdf_url"] = clean(row.get("pdf_url")) or clean(file_url)
                    break
        except Exception as exc:
            attempts.append({"source": "hal_title_for_acm", "error": str(exc)[:300]})
    if not abstract_is_real(row.get("abstract")) and clean(row.get("pdf_url")):
        abstract = _official_pdf_abstract(row)
        attempts.append({"source": "indexed_oa_pdf_for_acm", "status": "abstract_extracted" if abstract_is_real(abstract) else "no_abstract_extracted"})
        if abstract_is_real(abstract):
            row["abstract"] = abstract
    recent_arxiv_miss = (
        float(row.get("metadata", {}).get("checkpoint_mtime") or 0) >= time.time() - 86400
        and any(
            item.get("source") == "arxiv_title_match_for_acm" and item.get("status_code") == 200
            for item in attempts if isinstance(item, dict)
        )
    )
    if not abstract_is_real(row.get("abstract")) and allow_remote_arxiv and not recent_arxiv_miss:
        matched, lookup = arxiv_exact_title_match(row)
        attempts.append({"source": "arxiv_title_match_for_acm", **lookup})
        if matched is not None:
            row["abstract"] = clean(matched.get("abstract"))
            candidates = ARXIV_CHANNEL.pdf_candidates(matched)
            if candidates:
                row["pdf_url"] = clean(row.get("pdf_url")) or candidates[0]["url"]
    elif not abstract_is_real(row.get("abstract")) and recent_arxiv_miss:
        attempts.append({"source": "arxiv_title_match_for_acm", "status": "skipped_recent_exact_title_miss"})
    return row


def _indexed_enrich(row: dict[str, Any], *, allow_remote_arxiv: bool = True) -> dict[str, Any]:
    # These are optional per-paper fallbacks, not the authoritative base crawl.
    # One throttled index must not hold a complete venue run for 22.5 minutes.
    with bounded_request_policy(max_attempts=2, max_wait_seconds=15.0):
        return _indexed_enrich_once(row, allow_remote_arxiv=allow_remote_arxiv)


def exact_identity_enrich(row: dict[str, Any], *, allow_remote_arxiv: bool = True) -> dict[str, Any]:
    """Fill a real abstract only after an exact title/DOI identity match."""
    return _indexed_enrich(row, allow_remote_arxiv=allow_remote_arxiv)


def _batch_local_arxiv_enrich(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reuse the shared MCP arXiv index without loading every JSON shard."""
    wanted={}
    for row in rows:
        key=title_key(row.get("title"))
        if key and not abstract_is_real(row.get("abstract")):wanted.setdefault(key,[]).append(row)
    if not wanted:return rows
    def apply(paper,path):
        key=title_key(paper.get("title"));abstract=clean(paper.get("abstract"))
        if key not in wanted or not abstract_is_real(abstract):return
        remaining=[]
        for row in wanted[key]:
            if not _same_paper_candidate(row,title=paper.get("title"),authors=paper.get("authors"),doi=(paper.get("identifiers") or {}).get("doi")):
                remaining.append(row);continue
            row["abstract"]=abstract
            row["pdf_url"]=clean(row.get("pdf_url")) or clean(paper.get("pdf_url"))
            row.setdefault("metadata",{}).setdefault("indexed_enrichment",[]).append({
                "source":"local_arxiv_exact_title_cache","cache_path":str(path),
                "arxiv_versioned_id":(paper.get("identifiers") or {}).get("arxiv_versioned_id")})
        if remaining:wanted[key]=remaining
        else:wanted.pop(key,None)
    index=WORK_ROOT/"state"/"index.sqlite3"
    if index.is_file():
        db=None
        try:
            db=sqlite3.connect(f"file:{index}?mode=ro",uri=True,timeout=30)
            db.create_function("taste_title_key",1,title_key,deterministic=True)
            keys=list(wanted)
            for start in range(0,len(keys),500):
                chunk=keys[start:start+500]
                query="SELECT payload,directory FROM papers WHERE source='arxiv' AND taste_title_key(title) IN ("+",".join("?" for _ in chunk)+")"
                for payload,directory in db.execute(query,chunk):
                    apply(json.loads(payload),str(directory)+"/metadata.json")
        except sqlite3.Error:
            pass  # This optional index is rebuildable; independent sources remain available.
        finally:
            if db is not None:db.close()
    if not wanted:return rows
    for path in (METADATA_CACHE_ROOT/"arxiv").glob("*/*.json"):
        payload=read_json(path,{})
        for paper in payload.get("papers") or []:
            if isinstance(paper,dict):apply(paper,path)
        if not wanted:break
    return rows


def _batch_remote_arxiv_enrich(rows: list[dict[str, Any]]) -> dict[str, int]:
    pending = [row for row in rows if not abstract_is_real(row.get("abstract"))]
    stats = {"attempted": len(pending), "abstracts_filled": 0}
    if not pending:
        return stats
    for row, (matched, lookup) in zip(pending, arxiv_exact_title_matches(pending)):
        row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({
            "source": "arxiv_batch_exact_title_for_acm",
            **lookup,
        })
        if matched is None:
            continue
        row["abstract"] = clean(matched.get("abstract"))
        matched_ids = matched.get("identifiers") if isinstance(matched.get("identifiers"), dict) else {}
        row.setdefault("metadata", {})["abstract_source"] = "arxiv_exact_title"
        row["metadata"]["arxiv_identity"] = {
            key: clean(value)
            for key, value in matched_ids.items()
            if key.startswith("arxiv_") and clean(value)
        }
        candidates = ARXIV_CHANNEL.pdf_candidates(matched)
        if candidates:
            row["pdf_url"] = clean(row.get("pdf_url")) or candidates[0]["url"]
        if abstract_is_real(row.get("abstract")):
            stats["abstracts_filled"] += 1
    return stats


def _acm_stage_dir(venue_id: str, year: int):
    return DATA_ROOT / "state" / "venue-staging" / "acm" / venue_id / str(year)


def _acm_checkpoint_path(venue_id: str, year: int, row: dict[str, Any]):
    doi=clean((row.get("identifiers") or {}).get("doi")).lower()
    key="doi:"+doi if doi else title_key(row.get("title"))
    return _acm_stage_dir(venue_id, year) / f"{stable_id('paper', key).split(':', 1)[1]}.json"


def _restore_acm_checkpoints(venue_id: str, venue: str, year: int, rows: list[dict[str, Any]]) -> int:
    # Official accepted lists often omit DOIs. A later DOI-backed checkpoint must
    # remain discoverable by the same catalog title/authors instead of forcing
    # every retry to repeat all completed network enrichment.
    by_title={}
    for path in _acm_stage_dir(venue_id,year).glob("*.json"):
        payload=read_json(path,{})
        saved=payload.get("paper") if isinstance(payload,dict) else None
        if not isinstance(saved,dict) or payload.get("schema_version")!=2 or payload.get("venue_id")!=venue_id or payload.get("year")!=year:
            continue
        key=title_key(saved.get("title"));doi=clean((saved.get("identifiers") or {}).get("doi")).lower()
        if payload.get("title_key")!=key or clean(payload.get("doi")).lower()!=doi:continue
        if clean(saved.get("venue")).lower()!=clean(venue).lower() or clean(saved.get("year"))!=str(year):continue
        by_title.setdefault(key,[]).append((path.stat().st_mtime,path,saved,doi))
    restored=0
    for row in rows:
        expected_doi=clean((row.get("identifiers") or {}).get("doi")).lower()
        expected_authors=sorted(title_key(name) for name in row.get("authors") or [] if clean(name))
        matches={}
        for stamp,path,saved,doi in by_title.get(title_key(row.get("title")),[]):
            if expected_doi and doi!=expected_doi:continue
            if not expected_doi:
                if clean(saved.get("url"))!=clean(row.get("url")):continue
                observed_authors=sorted(title_key(name) for name in saved.get("authors") or [] if clean(name))
                if expected_authors and observed_authors!=expected_authors:continue
            identity=doi or "<unresolved>"
            if identity not in matches or stamp>matches[identity][0]:matches[identity]=(stamp,path,saved,doi)
        if any(key!="<unresolved>" for key in matches):matches.pop("<unresolved>",None)
        if len(matches)!=1:continue
        stamp,path,saved,doi=next(iter(matches.values()))
        for key in ("abstract","pdf_url"):
            if clean(saved.get(key)):row[key]=saved[key]
        row["identifiers"]={**(saved.get("identifiers") or {}),**(row.get("identifiers") or {})}
        if doi and not clean(row["identifiers"].get("doi")):row["identifiers"]["doi"]=doi
        if not row.get("authors") and saved.get("authors"):row["authors"]=saved["authors"]
        current=row.setdefault("metadata",{});prior=saved.get("metadata") or {}
        for key in ("indexed_enrichment","openaire_repository_urls","abstract_unavailable_verified",
                    "abstract_unavailable_evidence","official_title_variant_match"):
            if key in prior:current[key]=prior[key]
        if venue_id=="www" and prior.get("www_acm_detail_status")=="official_not_found":
            current["www_acm_detail_status"]="official_not_found"
        current["checkpoint_mtime"]=stamp
        restored+=1
    return restored


def _save_acm_checkpoint(venue_id: str, year: int, row: dict[str, Any]) -> None:
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    if not title_key(row.get("title")):
        return
    write_json(_acm_checkpoint_path(venue_id, year, row), {
        "schema_version": 2,
        "venue_id": venue_id,
        "year": year,
        "title_key": title_key(row.get("title")),
        "doi": clean((row.get("identifiers") or {}).get("doi")).lower(),
        "complete": abstract_is_available_or_verified(row) or (
            venue_id == "www"
            and metadata.get("www_acm_detail_status") == "official_not_found"
        ),
        "paper": row,
    })


def _write_acm_progress(venue_id: str, year: int, rows: list[dict[str, Any]], phase: str) -> None:
    write_json(_acm_stage_dir(venue_id, year) / "progress.json", {
        "schema_version": 1,
        "venue_id": venue_id,
        "year": year,
        "phase": phase,
        "total": len(rows),
        "abstracts_complete": sum(abstract_is_available_or_verified(row) for row in rows),
        "remaining": sum(not abstract_is_available_or_verified(row) for row in rows),
    })


def _batch_openalex_enrich(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match the original ACM DOI enrichment semantics without one request/paper."""
    if cooldown_remaining("openalex") > 0:
        for row in rows:
            row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({"source": "openalex_doi_for_acm_batch", "status": "skipped_persisted_long_cooldown", "cooldown_remaining_seconds": round(cooldown_remaining("openalex"), 3)})
        return rows
    by_doi = {
        clean((row.get("identifiers") or {}).get("doi")).lower(): row
        for row in rows
        if not abstract_is_real(row.get("abstract")) and clean((row.get("identifiers") or {}).get("doi"))
    }
    dois = sorted(by_doi)
    for offset in range(0, len(dois), 50):
        chunk = dois[offset:offset + 50]
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=15.0):
                response = get(
                    "https://api.openalex.org/works",
                    params=_openalex_params({"filter": "doi:" + "|".join(chunk), "per-page": 50, "select": "id,doi,display_name,abstract_inverted_index,best_oa_location,primary_location,authorships"}),
                    timeout=90,
                )
            if not response.ok:
                continue
            for item in response.json().get("results") or []:
                doi = clean(item.get("doi")).lower().removeprefix("https://doi.org/")
                row = by_doi.get(doi)
                if not row or title_key(item.get("display_name")) != title_key(row.get("title")):
                    continue
                abstract = _openalex_abstract(item.get("abstract_inverted_index"))
                if abstract_is_real(abstract):
                    row["abstract"] = abstract
                    row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({"source": "openalex_doi_for_acm_batch", **receipt(response)})
                best = item.get("best_oa_location") if isinstance(item.get("best_oa_location"), dict) else {}
                primary = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
                row["pdf_url"] = clean(row.get("pdf_url")) or clean(best.get("pdf_url")) or clean(primary.get("pdf_url"))
        except Exception:
            continue
    return rows


def _batch_semantic_scholar_enrich(
    rows: list[dict[str, Any]],
    *,
    max_wait_seconds: float = 15.0,
    accept_exact_doi_title_variants: bool = False,
) -> list[dict[str, Any]]:
    # Anonymous S2 commonly asks for a short pause. Let the bounded request
    # governor honor a small active cooldown instead of turning it into a
    # false permanent abstract gap; defer only genuinely long waits.
    if cooldown_remaining("semantic_scholar") > max_wait_seconds:
        return rows
    by_doi = {
        clean((row.get("identifiers") or {}).get("doi")).lower(): row
        for row in rows
        if not abstract_is_real(row.get("abstract")) and clean((row.get("identifiers") or {}).get("doi"))
    }
    dois = sorted(by_doi)
    for offset in range(0, len(dois), 500):
        chunk = dois[offset:offset + 500]
        try:
            with bounded_request_policy(
                max_attempts=2,
                max_wait_seconds=max_wait_seconds,
                wall_timeout_seconds=max(30.0, max_wait_seconds + 15.0),
            ):
                response = post(
                    "https://api.semanticscholar.org/graph/v1/paper/batch",
                    params={"fields": "title,abstract,openAccessPdf,externalIds"},
                    json_body={"ids": [f"DOI:{doi}" for doi in chunk]},
                    headers=semantic_scholar_headers(),
                    timeout=120,
                )
            if not response.ok:
                continue
            for item in response.json() or []:
                if not isinstance(item, dict):
                    continue
                external = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
                doi = clean(external.get("DOI")).lower()
                row = by_doi.get(doi)
                if not row or (
                    title_key(item.get("title")) != title_key(row.get("title"))
                    and not (
                        accept_exact_doi_title_variants
                        and doi
                        and doi == clean((row.get("identifiers") or {}).get("doi")).lower()
                    )
                ):
                    continue
                if abstract_is_real(item.get("abstract")):
                    row["abstract"] = clean(item.get("abstract"))
                    row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({"source": "semantic_scholar_doi_for_acm_batch", **receipt(response)})
                oa = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
                row["pdf_url"] = clean(row.get("pdf_url")) or clean(oa.get("url"))
        except Exception:
            continue
    return rows


def _openaire_values(value: Any) -> list[str]:
    """Flatten OpenAIRE's JSON-encoded XML scalar/list representation."""
    values = value if isinstance(value, list) else [value]
    result: list[str] = []
    for item in values:
        scalar = item.get("$") if isinstance(item, dict) else item
        text = clean(scalar)
        if text:
            result.append(text)
    return result


def _openaire_pdf_url(result: dict[str, Any]) -> str:
    pids = result.get("pid") if isinstance(result.get("pid"), list) else [result.get("pid")]
    for item in pids:
        if not isinstance(item, dict) or clean(item.get("@classid")).lower() != "arxiv":
            continue
        arxiv_id = clean(item.get("$"))
        if arxiv_id:
            return f"https://arxiv.org/pdf/{arxiv_id}"

    children = result.get("children") if isinstance(result.get("children"), dict) else {}
    child_rows = children.get("result") if isinstance(children.get("result"), list) else [children.get("result")]
    for child in child_rows:
        if not isinstance(child, dict):
            continue
        instances = child.get("instance") if isinstance(child.get("instance"), list) else [child.get("instance")]
        for instance in instances:
            if not isinstance(instance, dict):
                continue
            urls = _openaire_values(instance.get("url"))
            web = instance.get("webresource")
            if isinstance(web, dict):
                urls.extend(_openaire_values(web.get("url")))
            for url in urls:
                if re.search(r"\.pdf(?:$|[?#])", url, re.I):
                    return url
                if re.search(r"arxiv\.org/abs/", url, re.I):
                    return re.sub(r"/abs/", "/pdf/", url, flags=re.I)
    return ""


def _batch_openaire_enrich(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Use OpenAIRE's documented multi-DOI query for exact ACM enrichment.

    Query only rows still missing an abstract.  This keeps an anonymous full
    WWW run below OpenAIRE's hourly request allowance after the higher-yield
    Semantic Scholar batch and prevents one-request-per-paper behavior.
    """
    if cooldown_remaining("openaire") > 15:
        return rows
    by_doi = {
        clean((row.get("identifiers") or {}).get("doi")).lower(): row
        for row in rows
        if not abstract_is_real(row.get("abstract")) and clean((row.get("identifiers") or {}).get("doi"))
    }
    dois = sorted(by_doi)
    for offset in range(0, len(dois), 50):
        chunk = dois[offset:offset + 50]
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=15.0):
                response = get(
                    "https://api.openaire.eu/search/publications",
                    params={"doi": ",".join(chunk), "format": "json", "size": 100},
                    headers=_openaire_headers(),
                    timeout=90,
                )
            if not response.ok:
                continue
            results = (((response.json().get("response") or {}).get("results") or {}).get("result") or [])
            if isinstance(results, dict):
                results = [results]
            for wrapper in results:
                entity = ((wrapper.get("metadata") or {}).get("oaf:entity") or {}) if isinstance(wrapper, dict) else {}
                item = entity.get("oaf:result") if isinstance(entity, dict) else None
                if not isinstance(item, dict):
                    continue
                pids = item.get("pid") if isinstance(item.get("pid"), list) else [item.get("pid")]
                record_dois = {
                    clean(pid.get("$")).lower()
                    for pid in pids
                    if isinstance(pid, dict) and clean(pid.get("@classid")).lower() == "doi"
                }
                titles = _openaire_values(item.get("title"))
                for doi in record_dois & by_doi.keys():
                    row = by_doi[doi]
                    if not any(title_key(title) == title_key(row.get("title")) for title in titles):
                        continue
                    descriptions = [value for value in _openaire_values(item.get("description")) if len(value) >= 80]
                    if descriptions:
                        row["abstract"] = max(descriptions, key=len)
                    row["pdf_url"] = clean(row.get("pdf_url")) or _openaire_pdf_url(item)
                    if abstract_is_real(row.get("abstract")) or clean(row.get("pdf_url")):
                        row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({
                            "source": "openaire_doi_for_acm_batch",
                            **receipt(response),
                        })
        except Exception:
            continue
    return rows


def _openaire_v3_locations(item: dict[str, Any]) -> tuple[str, list[str]]:
    urls: list[str] = []
    pids = item.get("pids") if isinstance(item.get("pids"), list) else []
    for pid in pids:
        if not isinstance(pid, dict):
            continue
        if clean(pid.get("scheme")).lower() == "arxiv" and clean(pid.get("value")):
            urls.append(f"https://arxiv.org/pdf/{clean(pid.get('value'))}")
    for instance in item.get("instances") or []:
        if isinstance(instance, dict):
            urls.extend(clean(url) for url in (instance.get("urls") or []) if clean(url))
    urls = list(dict.fromkeys(urls))
    direct = next((url for url in urls if re.search(r"\.pdf(?:$|[?#])", url, re.I)), "")
    return direct, [url for url in urls if not re.fullmatch(r"https?://(?:dx\.)?doi\.org/.+", url, re.I)]


def _openaire_v3_dois(item: dict[str, Any]) -> set[str]:
    values: set[str] = set()
    for pid in item.get("pids") or []:
        if isinstance(pid, dict) and clean(pid.get("scheme")).lower() == "doi":
            values.add(clean(pid.get("value")).lower())
    for instance in item.get("instances") or []:
        if not isinstance(instance, dict):
            continue
        for identifier in instance.get("alternateIdentifiers") or []:
            if isinstance(identifier, dict) and clean(identifier.get("scheme")).lower() == "doi":
                values.add(clean(identifier.get("value")).lower())
    return values


def _batch_openaire_title_enrich(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve not-yet-registered ACM DOIs through exact OpenAIRE titles.

    OpenAIRE accepts at most four logical operators, hence five titles per
    request.  This path matters for current-year WWW records whose official
    ACM DOI exists in the program before Crossref and DOI-based indexes ingest
    it.  Exact normalized title equality remains mandatory.
    """
    if cooldown_remaining("openaire") > 15:
        return rows
    by_title = {
        title_key(row.get("title")): row
        for row in rows
        if not abstract_is_real(row.get("abstract")) and title_key(row.get("title"))
    }
    titles = [clean(row.get("title")).rstrip(".") for row in by_title.values()]
    for offset in range(0, len(titles), 5):
        chunk = [title.replace('"', "") for title in titles[offset:offset + 5]]
        expression = "(" + " OR ".join(f'"{title}"' for title in chunk) + ")"
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=15.0):
                response = get(
                    "https://api.openaire.eu/graph/v3/research-products",
                    params={"mainTitle": expression, "pageSize": 100},
                    headers=_openaire_headers(),
                    timeout=90,
                )
            if not response.ok:
                continue
            for item in response.json().get("results") or []:
                # OpenAIRE can return a same-title companion dataset carrying
                # the paper DOI.  Its dataset description is not a paper
                # abstract and its files are not paper full text.
                if not isinstance(item, dict) or clean(item.get("type")).lower() != "publication":
                    continue
                row = by_title.get(title_key(item.get("mainTitle")))
                if row is None:
                    continue
                candidate_dois = _openaire_v3_dois(item)
                candidate_doi = next(iter(candidate_dois), "")
                if not _same_paper_candidate(
                    row,
                    title=item.get("mainTitle"),
                    authors=item.get("authors") or item.get("creators"),
                    doi=candidate_doi,
                ):
                    continue
                descriptions = [clean(value) for value in (item.get("descriptions") or []) if len(clean(value)) >= 80]
                if descriptions:
                    row["abstract"] = max(descriptions, key=len)
                direct_pdf, repository_urls = _openaire_v3_locations(item)
                row["pdf_url"] = clean(row.get("pdf_url")) or direct_pdf
                if repository_urls:
                    metadata = row.setdefault("metadata", {})
                    metadata["openaire_repository_urls"] = list(dict.fromkeys([
                        *(metadata.get("openaire_repository_urls") or []),
                        *repository_urls,
                    ]))
                if abstract_is_real(row.get("abstract")) or clean(row.get("pdf_url")) or repository_urls:
                    row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({
                        "source": "openaire_exact_title_for_acm_batch",
                        **receipt(response),
                    })
        except Exception:
            continue
    return rows


def _chatpaper_cache_path():
    return DATA_ROOT / "state" / "chatpaper-acm-abstracts.json"


def _save_chatpaper_cache(cache: dict[str, Any]) -> None:
    path = _chatpaper_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock"):
        existing = read_json(path, {})
        if isinstance(existing, dict):
            existing.setdefault("titles", {}).update(cache.get("titles") or {})
            existing.setdefault("venues", {}).update(cache.get("venues") or {})
            completed = list(dict.fromkeys([*(existing.get("completed_tracks") or []), *(cache.get("completed_tracks") or [])]))
            existing["completed_tracks"] = completed
            cache.clear()
            cache.update(existing)
        write_json(path, cache)


def _chatpaper_scalar(payload: list[Any], reference: Any) -> Any:
    value = reference
    seen: set[int] = set()
    while type(value) is int and 0 <= value < len(payload) and value not in seen:
        seen.add(value)
        value = payload[value]
    if isinstance(value, list) and len(value) == 2 and value[0] in {"ShallowReactive", "Reactive", "Ref", "ShallowRef"}:
        return _chatpaper_scalar(payload, value[1])
    return value


def _chatpaper_page_rows(page_text: str, venue: str, year: int) -> list[dict[str, Any]]:
    soup = BeautifulSoup(page_text, "html.parser")
    node = soup.select_one("#__NUXT_DATA__")
    try:
        payload = json.loads((node.string or node.get_text()) if node else "")
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    if not isinstance(payload, list):
        return rows
    for value in payload:
        if not isinstance(value, dict) or not {"title", "abstract"}.issubset(value):
            continue
        title = re.sub(r"^\d+\.\s*", "", clean(_chatpaper_scalar(payload, value.get("title"))))
        abstract = clean(_chatpaper_scalar(payload, value.get("abstract")))
        paper_id = clean(_chatpaper_scalar(payload, value.get("id")))
        source_id = clean(_chatpaper_scalar(payload, value.get("source_id")))
        article_url = clean(_chatpaper_scalar(payload, value.get("article_url")))
        pdf_url = clean(_chatpaper_scalar(payload, value.get("pdf_url")))
        authors = _chatpaper_scalar(payload, value.get("authors"))
        key = title_key(title)
        if not key or key in seen:
            continue
        seen.add(key)
        doi_match = re.search(r"10\.\d{4,9}/[^\s<>]+", f"{source_id} {article_url}", re.I)
        rows.append({
            "title": title,
            "abstract": abstract if abstract_is_real(abstract) else "",
            "authors": authors,
            "doi": doi_match.group(0).rstrip(".,)").lower() if doi_match else "",
            "url": f"https://chatpaper.com/paper/{paper_id}" if paper_id.isdigit() else "",
            "pdf_url": pdf_url,
            "venue": venue,
            "year": year,
        })
    return rows


def _chatpaper_track_ids(venue: str, year: int, cache: dict[str, Any]) -> list[int]:
    venue_key = f"{venue}:{year}"
    venue_cache = cache.setdefault("venues", {})
    saved = venue_cache.get(venue_key) if isinstance(venue_cache, dict) else None
    if isinstance(saved, dict) and isinstance(saved.get("track_ids"), list) and saved.get("track_ids"):
        return [int(value) for value in saved["track_ids"] if str(value).isdigit()]
    root = get("https://chatpaper.com/venues", timeout=30)
    root.raise_for_status()
    soup = BeautifulSoup(root.text, "html.parser")
    target = f"{venue} {year}".lower()
    first_id = ""
    for link in soup.find_all("a", href=True):
        if target not in clean(link.get_text(" ", strip=True)).lower():
            continue
        match = re.search(r"[?&]id=(\d+)", str(link.get("href") or ""))
        if match:
            first_id = match.group(1)
            break
    track_ids: list[int] = []
    if first_id:
        page = get(f"https://chatpaper.com/venues?id={first_id}&page=1", timeout=30)
        page.raise_for_status()
        track_soup = BeautifulSoup(page.text, "html.parser")
        for link in track_soup.find_all("a", href=True):
            if "Papers" not in clean(link.get_text(" ", strip=True)):
                continue
            match = re.search(r"[?&]id=(\d+)", str(link.get("href") or ""))
            if match and int(match.group(1)) not in track_ids:
                track_ids.append(int(match.group(1)))
        if not track_ids:
            match = re.search(r"[?&]id=(\d+)", page.url)
            if match:
                track_ids.append(int(match.group(1)))
    venue_cache[venue_key] = {"track_ids": track_ids, "updated_at": time.time()}
    _save_chatpaper_cache(cache)
    return track_ids


def _chatpaper_enrich(rows: list[dict[str, Any]], venue_id: str, venue: str, year: int) -> dict[str, Any]:
    missing = {title_key(row.get("title")): row for row in rows if not abstract_is_real(row.get("abstract")) and title_key(row.get("title"))}
    stats = {"source": "chatpaper_title_for_acm", "attempted": len(missing), "abstracts_filled": 0, "track_ids": []}
    if not missing:
        return stats
    cache = read_json(_chatpaper_cache_path(), {})
    if not isinstance(cache, dict):
        cache = {}
    cached_titles = cache.setdefault("titles", {})

    def apply(item: dict[str, Any]) -> bool:
        key = title_key(item.get("title"))
        row = missing.get(key)
        item_doi = clean(item.get("doi")).lower()
        if row is None and item_doi:
            row = next((candidate for candidate in missing.values() if clean((candidate.get("identifiers") or {}).get("doi")).lower() == item_doi), None)
        abstract = clean(item.get("abstract"))
        if (
            row is None
            or not abstract_is_real(abstract)
            or not _same_paper_candidate(
                row,
                title=item.get("title"),
                authors=item.get("authors"),
                doi=item_doi,
            )
        ):
            return False
        row["abstract"] = abstract
        row["pdf_url"] = clean(row.get("pdf_url")) or clean(item.get("pdf_url"))
        row.setdefault("metadata", {}).setdefault("indexed_enrichment", []).append({
            "source": "chatpaper_title_for_acm",
            "url": clean(item.get("url")),
            "identity_gate": "exact_title_plus_exact_doi_or_author_overlap",
        })
        missing.pop(title_key(row.get("title")), None)
        stats["abstracts_filled"] += 1
        return True

    for key in list(missing):
        item = cached_titles.get(f"{venue}:{year}:{key}") if isinstance(cached_titles, dict) else None
        if isinstance(item, dict):
            apply(item)
    if missing and isinstance(cached_titles, dict):
        for item in cached_titles.values():
            if isinstance(item, dict) and item.get("venue") == venue and int(item.get("year") or 0) == year:
                apply(item)
    if not missing:
        return stats
    try:
        track_ids = _chatpaper_track_ids(venue, year, cache)
    except Exception as exc:
        stats["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return stats
    stats["track_ids"] = track_ids
    completed_tracks = cache.setdefault("completed_tracks", [])
    for track_id in track_ids:
        track_key = f"{venue}:{year}:{track_id}"
        if track_key in completed_tracks:
            continue
        seen_track_titles: set[str] = set()
        for page_number in range(1, 81):
            try:
                response = get(f"https://chatpaper.com/venues?id={track_id}&page={page_number}", timeout=30)
                response.raise_for_status()
            except Exception as exc:
                stats.setdefault("errors", []).append(f"track={track_id} page={page_number}: {type(exc).__name__}: {str(exc)[:200]}")
                break
            page_rows = _chatpaper_page_rows(response.text, venue, year)
            if not page_rows:
                completed_tracks.append(track_key)
                _save_chatpaper_cache(cache)
                break
            new_rows = [item for item in page_rows if title_key(item.get("title")) not in seen_track_titles]
            if not new_rows:
                completed_tracks.append(track_key)
                _save_chatpaper_cache(cache)
                break
            for item in new_rows:
                key = title_key(item.get("title"))
                seen_track_titles.add(key)
                if key in missing and not abstract_is_real(item.get("abstract")) and clean(item.get("url")):
                    try:
                        paper_page = get(clean(item.get("url")), timeout=30)
                        paper_page.raise_for_status()
                        paper_soup = BeautifulSoup(paper_page.text, "html.parser")
                        page_title_node = paper_soup.select_one(".doc-name-main")
                        page_abstract_node = paper_soup.select_one("#abstract.doc-abstract") or paper_soup.select_one(".doc-abstract")
                        page_title = re.sub(r"^\d+\.\s*", "", clean(page_title_node.get_text(" ", strip=True) if page_title_node else ""))
                        page_abstract = clean(page_abstract_node.get_text(" ", strip=True) if page_abstract_node else "")
                        if title_key(page_title) == key and abstract_is_real(page_abstract):
                            item["title"] = page_title
                            item["abstract"] = page_abstract
                    except Exception as exc:
                        stats.setdefault("errors", []).append(f"paper={item.get('url')}: {type(exc).__name__}: {str(exc)[:200]}")
                if abstract_is_real(item.get("abstract")):
                    cached_titles[f"{venue}:{year}:{key}"] = item
                apply(item)
            _save_chatpaper_cache(cache)
            if not missing:
                return stats
    stats["remaining"] = len(missing)
    return stats


WWW_TRACK_LABELS = {
    "workshop": "Workshop",
    "econ": "Economics, Online Markets and Human Computation",
    "graph": "Graph Algorithms and Modeling for the Web",
    "search": "Search and Retrieval-Augmented AI",
    "semantics": "Semantics and Knowledge",
    "social": "Social Networks and Social Media",
    "systems": "Systems and Infrastructure for Web, Mobile, and Web of Things",
    "security": "Security and Privacy",
    "mining": "Web Mining and Content Analysis",
    "recsys": "User Modeling, Personalization and Recommendation",
    "industry": "Industry Track",
    "history": "History of the Web",
    "demos": "Demonstrations",
    "short": "Short Papers",
    "web4good": "Web for Good",
    "respweb": "Responsible Web",
    "other": "Best Paper Candidates",
}


def _www_official_track(node: Any) -> str:
    card = node.find_parent(class_="session-card")
    if card:
        code = next(
            (value.removeprefix("track-") for value in card.get("class") or [] if value.startswith("track-")),
            "",
        )
        if code:
            return WWW_TRACK_LABELS.get(code, clean(code.replace("-", " ")).title())
    heading = node.find_previous(["h2", "h3", "h4"])
    return clean(heading.get_text(" ", strip=True) if heading else "")


def _sigir_official_track(node: Any) -> str:
    match = re.search(r"\[([a-z][a-z-]*)]", clean(node.get_text(" ", strip=True)), re.I)
    return clean(match.group(1).replace("-", " ")).title() if match else ""


def _cikm_official_track(node: Any) -> str:
    heading = node.find_previous(["h2", "h3", "h4"])
    return re.sub(
        r"^SESSION:\s*",
        "",
        clean(heading.get_text(" ", strip=True) if heading else ""),
        flags=re.I,
    )


def _dblp_xml_urls_from_index(
    index_html: str,
    index_url: str,
    venue_id: str,
    year: int,
    *,
    filename_prefix: str = "",
) -> list[str]:
    """Discover every DBLP TOC volume for a venue/year.

    DBLP sometimes splits one proceedings edition into multiple files (KDD
    2025 is ``kdd2025-1`` plus ``kdd2025-2``), so synthesizing one fixed
    ``<venue><year>.xml`` URL is not an exhaustion proof.
    """
    soup = BeautifulSoup(index_html, "html.parser")
    prefix = f"/db/conf/{venue_id}/"
    urls: list[str] = []
    for anchor in soup.find_all("a", href=True):
        absolute = urljoin(index_url, str(anchor.get("href") or ""))
        parsed = urlparse(absolute)
        if (parsed.hostname or "").lower() in {
            "dblp.org",
            "dblp.dagstuhl.de",
            "dblp.uni-trier.de",
        }:
            absolute = parsed._replace(
                scheme="https", netloc="dblp.org", params="", query="", fragment=""
            ).geturl()
        path = re.sub(r"[?#].*$", "", absolute)
        if prefix not in path or not path.lower().endswith(".html"):
            continue
        filename = path.rsplit("/", 1)[-1]
        if str(year) not in filename or filename.lower() == "index.html":
            continue
        if filename_prefix and not filename.lower().startswith(filename_prefix.lower()):
            continue
        xml_url = re.sub(r"\.html$", ".xml", path, flags=re.I)
        if xml_url not in urls:
            urls.append(xml_url)
    return urls


def _dblp_year_xml_urls(
    venue_id: str,
    year: int,
    fallback_template: str,
    *,
    filename_prefix: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    index_url = f"https://dblp.org/db/conf/{venue_id}/index.html"
    try:
        response = _response(index_url, timeout=90)
        urls = _dblp_xml_urls_from_index(
            response.text, response.url, venue_id, year, filename_prefix=filename_prefix
        )
        return urls, [receipt(response)]
    except ServiceRequestDeferred:
        raise
    except Exception:
        pass
    # Retain a deterministic fallback for temporary index-page failures.  The
    # subsequent request must still succeed before the crawl can be certified.
    return [fallback_template.format(year=year)], []


def _official_title_pages(
    year: int,
    urls: list[str],
    parser: Callable[[str, str, int, list[dict[str, Any]]], tuple[list[dict[str, Any]], dict[str, Any]]],
    *,
    retain_route_errors: bool = False,
    stop_after_first_catalog: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    for url in urls:
        try:
            response = get(url, timeout=60)
            if response.status_code == 404:
                receipts.append(receipt(response))
                continue
            response.raise_for_status()
        except Exception as exc:
            if retain_route_errors:
                receipts.append({
                    "url": url,
                    "status_code": None,
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:500],
                })
            continue
        page_receipt = receipt(response)
        page_rows, metrics = parser(response.text, response.url, year, rows)
        rows.extend(page_rows)
        page_receipt.update(metrics)
        receipts.append(page_receipt)
        if page_rows and stop_after_first_catalog:
            break
    return rows, receipts


def _valid_official_title(title: str) -> bool:
    lowered = title.lower()
    return bool(
        looks_like_title(title)
        and len(title) <= 500
        and len(title.split()) <= 40
        and not any(marker in lowered for marker in (
            "call for papers", "accepted papers", "conference program", "privacy policy",
        ))
    )


def _www_title_page(
    page_html: str,
    source_url: str,
    year: int,
    existing_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    soup = BeautifulSoup(page_html, "html.parser")
    candidates = soup.select("li.paper-item") or [
        node for node in soup.find_all("li") if node.select_one(".paper-id")
    ]
    by_title = {title_key(row.get("title")): row for row in existing_rows}
    by_doi = {
        clean((row.get("identifiers") or {}).get("doi")).lower(): row
        for row in existing_rows
        if isinstance(row.get("identifiers"), dict)
        and clean((row.get("identifiers") or {}).get("doi"))
    }
    new_rows: list[dict[str, Any]] = []
    unique_candidates: set[str] = set()
    parsed_candidates: set[str] = set()
    unidentified_candidates: list[str] = []
    non_paper_candidates: list[str] = []
    for node in candidates:
        anchor = node.find("a", href=True)
        author_node = node.select_one(".paper-authors")
        title_node = node.select_one(".title, .paper-title, h3, h4") or anchor
        if title_node is not None:
            title = clean(title_node.get_text(" ", strip=True))
        else:
            title = clean(node.get_text(" ", strip=True))
            paper_id = node.select_one(".paper-id")
            if paper_id is not None:
                title = title.removeprefix(clean(paper_id.get_text(" ", strip=True))).strip()
            author_text = clean(author_node.get_text(" ", strip=True) if author_node else "")
            if author_text and title.endswith(author_text):
                title = re.sub(r"\s+(?:—|–|--|-)\s*$", "", title[:-len(author_text)]).strip()
        locator = clean(
            (anchor.get("data-acm") or anchor.get("href")) if anchor else ""
        )
        lowered_title = title.lower()
        if locator in {"", "#"} and (
            lowered_title == "panel"
            or lowered_title.startswith("welcome by ")
            or "test of time winner presentation" in lowered_title
        ):
            non_paper_candidates.append(title)
            continue
        if not _valid_official_title(title):
            unidentified_candidates.append(clean(node.get_text(" ", strip=True))[:200])
            continue
        key = title_key(title)
        identity = f"title:{key}"
        detail_url = urljoin(source_url, str(anchor.get("href") or "")) if anchor else ""
        doi_match = re.search(r"10\.1145/\d+(?:\.\d+)?", f"{detail_url} {node.get_text(' ', strip=True)}", re.I)
        doi = doi_match.group(0).lower() if doi_match else ""
        unique_candidates.add(identity)
        track = _www_official_track(node)
        existing = by_doi.get(doi) if doi else None
        existing = existing or by_title.get(key)
        if existing is not None:
            if track and clean(existing.get("track")) == "Best Paper Candidates" and track != "Best Paper Candidates":
                existing["categories"] = [track]
                set_track(existing, track, source="www_official_research_track")
            parsed_candidates.add(identity)
            continue
        authors = [
            clean(value)
            for value in re.split(
                r"\s*(?:,|\band\b)\s*",
                author_node.get_text(" ", strip=True) if author_node else "",
                flags=re.I,
            )
            if clean(value)
        ]
        row = {"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": detail_url, "pdf_url": "", "venue": "WWW", "categories": [track] if track else [], "identifiers": {"doi": doi}, "metadata": {"official_accepted_source": source_url}}
        set_track(row, track, source="www_official_program_section")
        new_rows.append(row)
        by_title[key] = row
        if doi:
            by_doi[doi] = row
        parsed_candidates.add(identity)
    return new_rows, {
        "catalog_container_count": len(candidates),
        "catalog_candidate_count": len(candidates) - len(non_paper_candidates),
        "catalog_unique_candidate_count": len(unique_candidates),
        "catalog_candidate_identities": sorted(unique_candidates),
        "catalog_parsed_count": len(parsed_candidates),
        "catalog_parsed_identities": sorted(parsed_candidates),
        "catalog_unidentified_candidate_count": len(unidentified_candidates),
        "catalog_unidentified_candidate_examples": unidentified_candidates[:5],
        "catalog_unparsed_candidate_count": len(unique_candidates - parsed_candidates),
        "catalog_non_paper_container_count": len(non_paper_candidates),
        "catalog_non_paper_container_examples": non_paper_candidates[:5],
    }


def _sigir_title_page(
    page_html: str,
    source_url: str,
    year: int,
    existing_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    page_soup = BeautifulSoup(page_html, "html.parser")
    accepted_items = page_soup.select("li.accepted-paper-item")
    if accepted_items:
        track_labels = {
            "full papers": "Full",
            "short papers": "Short",
            "resource and repro papers": "Resource & Reproducibility",
            "demonstration papers": "Demo",
            "perspectives": "Perspective",
            "low resource papers": "Low Resource",
            "doctoral consortium": "Doctoral Consortium",
            "sirip/industry track": "Industry",
            "tois papers": "TOIS",
        }
        seen = {title_key(row.get("title")) for row in existing_rows}
        rows: list[dict[str, Any]] = []
        for node in accepted_items:
            heading = node.find_previous("h2")
            label = clean(heading.get_text(" ", strip=True) if heading else "").lower()
            track = track_labels.get(label)
            title_node = node.select_one(".accepted-paper-title")
            author_node = node.select_one(".accepted-paper-author")
            title = clean(title_node.get_text(" ", strip=True) if title_node else "")
            authors = [
                clean(value)
                for value in re.split(
                    r"\s*(?:,|\band\b)\s*",
                    author_node.get_text(" ", strip=True) if author_node else "",
                    flags=re.I,
                )
                if clean(value)
            ]
            key = title_key(title)
            if not track or not _valid_official_title(title) or not authors or key in seen:
                raise IncompleteCatalogError(
                    f"SIGIR {year} official accepted catalog has an unknown track or incomplete paper"
                )
            seen.add(key)
            row = {
                "title": title,
                "abstract": "",
                "authors": authors,
                "published": "",
                "year": year,
                "url": source_url,
                "pdf_url": "",
                "venue": "SIGIR",
                "categories": [track],
                "identifiers": {},
                "metadata": {"official_accepted_source": source_url},
            }
            set_track(row, track, source="sigir_official_accepted_track")
            rows.append(row)
        return rows, {
            "catalog_candidate_count": len(accepted_items),
            "catalog_parsed_count": len(rows),
        }
    accordion_items = page_soup.select("main .pp-accordion-item")
    if accordion_items:
        track_labels = {
            "long papers": "Full",
            "perspectives papers": "Perspective",
            "short papers": "Short",
            "resource papers": "Resource",
            "demonstrations": "Demo",
            "doctoral consortium papers": "Doctoral Consortium",
        }
        seen = {title_key(row.get("title")) for row in existing_rows}
        rows: list[dict[str, Any]] = []
        candidate_count = 0
        for item in accordion_items:
            label_node = item.select_one(".pp-accordion-title-text")
            label = clean(label_node.get_text(" ", strip=True) if label_node else "").lower()
            track = track_labels.get(label)
            content = item.select_one(".pp-accordion-tab-content")
            containers = [
                node for node in (content.find_all("p", recursive=False) if content else [])
                if clean(node.get_text(" ", strip=True))
            ]
            if not track or not containers:
                raise IncompleteCatalogError(
                    f"SIGIR {year} official accepted-papers page has an unknown or empty track: {label}"
                )
            candidate_count += len(containers)
            for node in containers:
                title_node = node.find("strong")
                title = clean(title_node.get_text(" ", strip=True) if title_node else "")
                text = clean(node.get_text(" ", strip=True))
                remainder = clean(text[len(title):]) if title and text.startswith(title) else ""
                authors = [
                    clean(value)
                    for value in re.split(r"\s*(?:,|\band\b)\s*", remainder, flags=re.I)
                    if clean(value)
                ]
                key = title_key(title)
                if not _valid_official_title(title) or not authors or key in seen:
                    raise IncompleteCatalogError(
                        f"SIGIR {year} official {track} catalog has incomplete or duplicate paper metadata"
                    )
                seen.add(key)
                row = {
                    "title": title,
                    "abstract": "",
                    "authors": authors,
                    "published": "",
                    "year": year,
                    "url": source_url,
                    "pdf_url": "",
                    "venue": "SIGIR",
                    "categories": [track],
                    "identifiers": {},
                    "metadata": {"official_accepted_source": source_url},
                }
                set_track(row, track, source="sigir_official_accepted_track")
                rows.append(row)
        return rows, {
            "catalog_candidate_count": candidate_count,
            "catalog_parsed_count": len(rows),
        }
    post_body = page_soup.select_one("section#post-section .post-body")
    if post_body:
        track_labels = {
            "full papers": "Full",
            "perspectives papers": "Perspective",
            "reproducibility papers": "Reproducibility",
            "short papers": "Short",
            "resource papers": "Resource",
            "demos": "Demo",
            "sirip papers": "Industry",
        }
        containers = [
            node for node in post_body.find_all("p", recursive=False)
            if node.find(["b", "strong"])
        ]
        seen = {title_key(row.get("title")) for row in existing_rows}
        rows: list[dict[str, Any]] = []
        for node in containers:
            heading = node.find_previous("h4")
            label = clean(heading.get_text(" ", strip=True) if heading else "").lower()
            track = track_labels.get(label)
            title_node = node.find(["b", "strong"])
            title = clean(title_node.get_text(" ", strip=True) if title_node else "")
            text = clean(node.get_text(" ", strip=True))
            author_fragments = []
            if title_node is not None:
                for sibling in title_node.next_siblings:
                    fragment = clean(
                        sibling.get_text(" ", strip=True)
                        if hasattr(sibling, "get_text")
                        else str(sibling)
                    )
                    if fragment:
                        author_fragments.append(fragment)
            if any(" - " in fragment for fragment in author_fragments):
                authors = [
                    clean(fragment.split(" - ", 1)[0])
                    for fragment in author_fragments
                    if clean(fragment.split(" - ", 1)[0])
                ]
            else:
                remainder = clean(text[len(title):]) if title and text.startswith(title) else ""
                authors = [
                    clean(value)
                    for value in re.split(r"\s*(?:,|\band\b)\s*", remainder, flags=re.I)
                    if clean(value)
                ]
            key = title_key(title)
            if not track or not _valid_official_title(title) or not authors or key in seen:
                raise IncompleteCatalogError(
                    f"SIGIR {year} official accepted catalog has an unknown track or incomplete paper"
                )
            seen.add(key)
            row = {
                "title": title,
                "abstract": "",
                "authors": authors,
                "published": "",
                "year": year,
                "url": source_url,
                "pdf_url": "",
                "venue": "SIGIR",
                "categories": [track],
                "identifiers": {},
                "metadata": {"official_accepted_source": source_url},
            }
            set_track(row, track, source="sigir_official_accepted_track")
            rows.append(row)
        if containers:
            return rows, {
                "catalog_candidate_count": len(containers),
                "catalog_parsed_count": len(rows),
            }
    decoded = html.unescape(page_html).replace("\\u003c", "<").replace("\\u003e", ">").replace("\\u0026", "&")
    embedded = "".join(re.findall(r"<p(?:\s[^>]*)?>.*?</p>", decoded, re.I | re.S))
    soup = BeautifulSoup(embedded, "html.parser")
    candidates = [
        node for node in soup.find_all("p")
        if node.find("i") and re.search(r"\[[a-z][a-z-]*]", node.get_text(" ", strip=True), re.I)
    ]
    seen = {title_key(row.get("title")) for row in existing_rows}
    rows: list[dict[str, Any]] = []
    for node in candidates:
        title_node = node.find("i")
        title = clean(title_node.get_text(" ", strip=True) if title_node else "")
        key = title_key(title)
        if not _valid_official_title(title) or key in seen:
            continue
        anchor = node.find("a", href=True)
        detail_url = urljoin(source_url, str(anchor.get("href") or "")) if anchor else ""
        text = clean(node.get_text(" ", strip=True))
        doi_match = re.search(r"10\.1145/\d+(?:\.\d+)?", f"{detail_url} {text}", re.I)
        remainder = text.replace("\\n", " ").split(title, 1)[-1]
        authors = [clean(value) for value in re.split(r"\s*(?:,|\band\b)\s*", remainder, flags=re.I) if clean(value)]
        track = _sigir_official_track(node)
        row = {"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": detail_url, "pdf_url": "", "venue": "SIGIR", "categories": [track] if track else [], "identifiers": {"doi": doi_match.group(0) if doi_match else ""}, "metadata": {"official_accepted_source": source_url}}
        set_track(row, track, source="sigir_official_program_section")
        rows.append(row)
        seen.add(key)
    return rows, {"catalog_candidate_count": len(candidates), "catalog_parsed_count": len(rows)}


def _cikm_title_page(
    page_html: str,
    source_url: str,
    year: int,
    existing_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    soup = BeautifulSoup(page_html, "html.parser")
    candidates = [node for node in soup.find_all("tr") if len(node.find_all("td", recursive=False)) >= 2]
    seen = {title_key(row.get("title")) for row in existing_rows}
    rows: list[dict[str, Any]] = []
    for node in candidates:
        cells = node.find_all(["td", "th"], recursive=False)
        title = clean(cells[1].get_text(" ", strip=True))
        key = title_key(title)
        if not _valid_official_title(title) or key in seen:
            continue
        anchor = node.find("a", href=True)
        detail_url = urljoin(source_url, str(anchor.get("href") or "")) if anchor else ""
        doi_match = re.search(r"10\.1145/\d+(?:\.\d+)?", f"{detail_url} {node.get_text(' ', strip=True)}", re.I)
        authors: list[str] = []
        if len(cells) >= 3:
            for affiliation in cells[2].find_all("i"):
                affiliation.decompose()
            authors = [clean(value) for value in re.split(r"\s*(?:,|\band\b)\s*", cells[2].get_text(" ", strip=True), flags=re.I) if clean(value)]
        track = _cikm_official_track(node)
        row = {"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": detail_url, "pdf_url": "", "venue": "CIKM", "categories": [track] if track else [], "identifiers": {"doi": doi_match.group(0) if doi_match else ""}, "metadata": {"official_accepted_source": source_url}}
        set_track(row, track, source="cikm_official_program_section")
        rows.append(row)
        seen.add(key)
    return rows, {"catalog_candidate_count": len(candidates), "catalog_parsed_count": len(rows)}


def _official_www_title_seed(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows, receipts = _official_title_pages(
        year,
        [
            f"https://www{year}.thewebconf.org/program/full-schedule.html",
            f"https://www{year}.thewebconf.org/accepted/research-tracks.html",
        ],
        _www_title_page,
    )
    final_short_rows, final_short_receipts = _official_title_pages(
        year,
        [f"https://www{year}.thewebconf.org/accepted/short-papers.html"],
        _www_title_page,
        retain_route_errors=True,
    )
    if final_short_rows:
        final_short_titles = {title_key(row.get("title")) for row in final_short_rows}
        for row in rows:
            if clean(row.get("track")) == "Short Papers":
                row.setdefault("metadata", {})["www_final_short_title_present"] = (
                    title_key(row.get("title")) in final_short_titles
                )
        final_short_receipts[-1].update({
            "membership_evidence": "www_final_accepted_short_papers_page",
            "membership_title_count": len(final_short_titles),
        })
    final_workshop_rows, final_workshop_receipts = _official_title_pages(
        year,
        [f"https://www{year}.thewebconf.org/accepted/workshop-papers.html"],
        _www_title_page,
        retain_route_errors=True,
    )
    if final_workshop_rows:
        final_workshop_titles = {title_key(row.get("title")) for row in final_workshop_rows}
        for row in rows:
            if clean(row.get("track")) == "Workshop":
                row.setdefault("metadata", {})["www_final_workshop_title_present"] = (
                    title_key(row.get("title")) in final_workshop_titles
                )
        final_workshop_receipts[-1].update({
            "membership_evidence": "www_final_accepted_workshop_page",
            "membership_title_count": len(final_workshop_titles),
        })
    candidate_identities = {
        clean(identity)
        for item in receipts
        for identity in item.get("catalog_candidate_identities") or []
        if clean(identity)
    }
    parsed_identities = {
        clean(identity)
        for item in receipts
        for identity in item.get("catalog_parsed_identities") or []
        if clean(identity)
    }
    unidentified_count = sum(
        int(item.get("catalog_unidentified_candidate_count") or 0)
        for item in receipts
    )
    row_identities = {f"title:{title_key(row.get('title'))}" for row in rows}
    if unidentified_count or candidate_identities != parsed_identities or candidate_identities != row_identities:
        raise IncompleteCatalogError(
            f"WWW {year} official catalog containers do not close over parsed identities: "
            f"candidates={len(candidate_identities)}, parsed={len(parsed_identities)}, "
            f"rows={len(row_identities)}, unidentified={unidentified_count}"
        )
    if receipts:
        receipts[-1].update({
            "catalog_union_candidate_identities": sorted(candidate_identities),
            "catalog_union_parsed_identities": sorted(parsed_identities),
            "catalog_union_unique_candidate_count": len(candidate_identities),
            "catalog_union_unidentified_candidate_count": unidentified_count,
            "catalog_union_unparsed_candidate_count": len(candidate_identities - parsed_identities),
        })
    if any(clean(row.get("track")) == "Best Paper Candidates" for row in rows):
        raise IncompleteCatalogError(
            f"WWW {year} award-session papers could not be bound to their scientific research track"
        )
    return rows, [*receipts, *final_short_receipts, *final_workshop_receipts]


def _official_sigir_title_seed(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    structured_index_url = f"https://sigir-{year}.github.io/program_papers.html"
    try:
        index_response = get(structured_index_url, timeout=60)
        index_response.raise_for_status()
        jsonl_match = re.search(
            r"loadJSONL\(\s*['\"]([^'\"]+\.jsonl)['\"]\s*\)",
            index_response.text,
            re.I,
        )
        if jsonl_match:
            jsonl_url = urljoin(index_response.url, jsonl_match.group(1))
            data_response = get(jsonl_url, timeout=60)
            data_response.raise_for_status()
            track_labels = {
                "dc": "Doctoral Consortium",
                "de": "Demo",
                "fp": "Full",
                "pp": "Perspective",
                "rr": "Resource & Reproducibility",
                "sp": "Short",
                "si": "Industry",
            }
            excluded_prefixes = {"kn", "tt", "wk"}
            rows: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            seen_titles: set[str] = set()
            source_count = 0
            excluded_counts: dict[str, int] = {}
            for line in data_response.text.splitlines():
                if not line.strip():
                    continue
                source_count += 1
                item = json.loads(line)
                submission_id = clean(item.get("submssion_id") or item.get("submission_id")).lower()
                prefix = submission_id[:2]
                if prefix in excluded_prefixes:
                    excluded_counts[prefix] = excluded_counts.get(prefix, 0) + 1
                    continue
                track = track_labels.get(prefix)
                title = clean(item.get("title"))
                authors = [
                    clean(author.get("name"))
                    for author in (item.get("authors") or [])
                    if isinstance(author, dict) and clean(author.get("name"))
                ]
                key = title_key(title)
                if (
                    not track
                    or not submission_id
                    or submission_id in seen_ids
                    or not _valid_official_title(title)
                    or not authors
                    or key in seen_titles
                ):
                    raise IncompleteCatalogError(
                        f"SIGIR {year} official structured accepted catalog has incomplete or duplicate paper metadata"
                    )
                seen_ids.add(submission_id)
                seen_titles.add(key)
                row = {
                    "title": title,
                    "abstract": "",
                    "authors": authors,
                    "published": "",
                    "year": year,
                    "url": index_response.url,
                    "pdf_url": "",
                    "venue": "SIGIR",
                    "categories": [track],
                    "identifiers": {},
                    "metadata": {
                        "official_accepted_source": index_response.url,
                        "official_submission_id": submission_id,
                    },
                }
                set_track(row, track, source="sigir_official_accepted_track")
                rows.append(row)
            excluded_count = sum(excluded_counts.values())
            if not rows or source_count != len(rows) + excluded_count:
                raise IncompleteCatalogError(
                    f"SIGIR {year} official structured accepted catalog does not close over its records"
                )
            index_receipt = receipt(index_response)
            index_receipt.update({
                "catalog_candidate_count": len(rows),
                "catalog_parsed_count": len(rows),
                "catalog_source_record_count": source_count,
                "catalog_excluded_non_paper_count": excluded_count,
                "catalog_excluded_prefix_counts": excluded_counts,
                "catalog_data_receipt": receipt(data_response),
            })
            return rows, [index_receipt]
    except IncompleteCatalogError:
        raise
    except Exception:
        pass
    split_catalog_url = f"https://sigir.org/sigir{year}/program/accepted-papers/"
    try:
        landing = get(split_catalog_url, timeout=60)
        landing.raise_for_status()
        landing_soup = BeautifulSoup(landing.content.decode("utf-8"), "html.parser")
        track_labels = {
            "full-papers": "Full",
            "short-papers": "Short",
            "perspectives-papers": "Perspective",
            "reproducibility-papers": "Reproducibility",
            "demo-papers": "Demo",
            "resource-papers": "Resource",
            "sirip-industrial-track": "Industry",
            "doctoral-consortium-papers": "Doctoral Consortium",
        }
        prefix = urlparse(landing.url).path.rstrip("/") + "/"
        child_urls: dict[str, str] = {}
        unknown_tracks: set[str] = set()
        for anchor in landing_soup.find_all("a", href=True):
            child_url = urljoin(landing.url, str(anchor.get("href") or ""))
            parsed = urlparse(child_url)
            if parsed.netloc.lower() != urlparse(landing.url).netloc.lower():
                continue
            path = parsed.path.rstrip("/") + "/"
            if not path.startswith(prefix) or path == prefix:
                continue
            slug = path[len(prefix):].strip("/")
            if "/" in slug:
                continue
            if slug not in track_labels:
                unknown_tracks.add(slug)
                continue
            child_urls[slug] = child_url
        if child_urls:
            if unknown_tracks:
                raise IncompleteCatalogError(
                    f"SIGIR {year} split accepted catalog has unknown tracks: {sorted(unknown_tracks)}"
                )
            rows: list[dict[str, Any]] = []
            seen: dict[str, tuple[str, tuple[str, ...]]] = {}
            child_receipts: list[dict[str, Any]] = []
            container_count = 0
            duplicate_count = 0
            for slug, child_url in child_urls.items():
                response = get(child_url, timeout=60)
                response.raise_for_status()
                soup = BeautifulSoup(response.content.decode("utf-8"), "html.parser")
                containers = [
                    node for node in soup.select(".avia_textblock p")
                    if node.find(["strong", "b"])
                ]
                if not containers:
                    raise IncompleteCatalogError(
                        f"SIGIR {year} official {track_labels[slug]} catalog is empty"
                    )
                parsed_count = 0
                for node in containers:
                    container_count += 1
                    title_node = node.find(["strong", "b"])
                    title = clean(title_node.get_text(" ", strip=True) if title_node else "")
                    title = re.sub(r"^(?:●|â)\s*", "", title)
                    text = clean(node.get_text(" ", strip=True))
                    remainder = clean(text[len(title):]) if text.startswith(title) else ""
                    if not remainder:
                        bullet_title = clean(f"● {title}")
                        remainder = clean(text[len(bullet_title):]) if text.startswith(bullet_title) else ""
                    authors = [
                        clean(value)
                        for value in re.split(r"\s*(?:,|\band\b)\s*", remainder, flags=re.I)
                        if clean(value)
                    ]
                    key = title_key(title)
                    identity = (track_labels[slug], tuple(authors))
                    if not _valid_official_title(title) or not authors:
                        raise IncompleteCatalogError(
                            f"SIGIR {year} official {track_labels[slug]} catalog has incomplete paper metadata"
                        )
                    if key in seen:
                        if seen[key] != identity:
                            raise IncompleteCatalogError(
                                f"SIGIR {year} official split catalog has a conflicting duplicate title"
                            )
                        duplicate_count += 1
                        continue
                    seen[key] = identity
                    row = {
                        "title": title,
                        "abstract": "",
                        "authors": authors,
                        "published": "",
                        "year": year,
                        "url": child_url,
                        "pdf_url": "",
                        "venue": "SIGIR",
                        "categories": [track_labels[slug]],
                        "identifiers": {},
                        "metadata": {"official_accepted_source": child_url},
                    }
                    set_track(row, track_labels[slug], source="sigir_official_accepted_track")
                    rows.append(row)
                    parsed_count += 1
                child_receipt = receipt(response)
                child_receipt.update({
                    "catalog_track": track_labels[slug],
                    "catalog_container_count": len(containers),
                    "catalog_parsed_count": parsed_count,
                })
                child_receipts.append(child_receipt)
            landing_receipt = receipt(landing)
            landing_receipt.update({
                "catalog_candidate_count": len(rows),
                "catalog_parsed_count": len(rows),
                "catalog_container_count": container_count,
                "catalog_duplicate_count": duplicate_count,
                "catalog_track_count": len(child_urls),
                "catalog_track_receipts": child_receipts,
            })
            return rows, [landing_receipt]
    except IncompleteCatalogError:
        raise
    except Exception:
        pass
    return _official_title_pages(
        year,
        [
            f"https://sigir.org/sigir{year}/accepted-papers/",
            f"https://sigir.org/sigir{year}/program/accepted/",
            f"https://sigir{year}.org/en-AU/pages/program/accepted-papers",
            f"https://sigir{year}.dei.unipd.it/accepted-papers.html",
            f"https://sigir{year}.dei.unipd.it/proceedings.html",
        ],
        _sigir_title_page,
        stop_after_first_catalog=True,
    )


def _official_cikm_title_seed(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return _official_title_pages(
        year,
        [
            f"https://www.cikm{year}.org/program/accepted-papers",
            f"https://cikm{year}.org/program/accepted-papers",
            f"https://cikm{year}.org/program/proceedings",
        ],
        _cikm_title_page,
        retain_route_errors=True,
        stop_after_first_catalog=True,
    )


def _official_cikm_proceedings(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read CIKM's published proceedings mirror when it embeds every abstract.

    The accepted-papers table is only a preliminary title pool. CIKM 2025's
    official proceedings page is materially stronger: each published item has
    an ACM DOI, authors, and the full abstract in the page itself. Treat that
    page as the authoritative corpus instead of unioning it with broader DBLP
    or preliminary accepted-paper rows that cannot all be abstract-enriched.
    """
    url = f"https://cikm{year}.org/program/proceedings"
    try:
        response = _response(url, timeout=120)
    except Exception:
        return [], []
    soup = BeautifulSoup(response.text, "html.parser")
    requests = [receipt(response)]
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    anchors = soup.select('a.sub_title_3[href*="dl.acm.org/doi/"]')
    wordpress_layout = False
    if not anchors:
        api_url = f"https://public-api.wordpress.com/wp/v2/sites/cikm{year}.org/pages"
        try:
            api_response = get(api_url, params={"slug": "proceedings"}, timeout=120)
            api_response.raise_for_status()
            pages = api_response.json()
            rendered = (
                ((pages[0].get("content") or {}).get("rendered"))
                if isinstance(pages, list) and pages and isinstance(pages[0], dict)
                else ""
            )
            archive_soup = BeautifulSoup(rendered, "html.parser")
            archive_anchors = archive_soup.select('h3 > a[href*="dl.acm.org/doi/"]')
            if archive_anchors:
                soup = archive_soup
                anchors = archive_anchors
                wordpress_layout = True
                requests.insert(0, receipt(api_response))
            else:
                requests.append(receipt(api_response))
        except Exception:
            pass
    candidate_count = len({clean(anchor.get("href")) for anchor in anchors if clean(anchor.get("href"))})
    for anchor in anchors:
        title = clean(anchor.get_text(" ", strip=True))
        key = title_key(title)
        if not looks_like_title(title) or key in seen:
            continue
        if wordpress_layout:
            heading = anchor.find_parent("h3")
            authors_node = heading.find_next_sibling("ul") if heading else None
            abstract_parts: list[str] = []
            sibling = authors_node.find_next_sibling() if authors_node else None
            while sibling is not None and getattr(sibling, "name", None) not in {"h2", "h3"}:
                if getattr(sibling, "name", None) == "p":
                    value = clean(sibling.get_text(" ", strip=True))
                    if value:
                        abstract_parts.append(value)
                sibling = sibling.find_next_sibling()
            abstract = clean(" ".join(abstract_parts))
            session_node = heading.find_previous("h2") if heading else None
        else:
            abstract_node = anchor.find_next("div", class_="sub_txt")
            authors_node = anchor.find_next("ul", class_="proceed_name_list_han")
            abstract = clean(abstract_node.get_text(" ", strip=True) if abstract_node else "")
            session_node = anchor.find_previous(
                lambda node: getattr(node, "name", None) in {"div", "h2", "h3", "h4"}
                and "SESSION:" in clean(node.get_text(" ", strip=True))
            )
        authors = [clean(node.get_text(" ", strip=True)) for node in authors_node.select("li")] if authors_node else []
        detail_url = urljoin(url, str(anchor.get("href") or ""))
        doi_match = re.search(r"10\.1145/\d+(?:\.\d+)?", detail_url, re.I)
        session = re.sub(
            r"^SESSION:\s*", "", clean(session_node.get_text(" ", strip=True) if session_node else ""), flags=re.I
        )
        seen.add(key)
        row={
            "title": title,
            "abstract": abstract,
            "authors": authors,
            "published": "",
            "year": year,
            "url": detail_url,
            "pdf_url": f"https://dl.acm.org/doi/pdf/{doi_match.group(0)}" if doi_match else "",
            "venue": "CIKM",
            "categories": [session] if session else [],
            "identifiers": {"doi": doi_match.group(0) if doi_match else ""},
            "metadata": {
                "official_proceedings_source": (
                    f"https://public-api.wordpress.com/wp/v2/sites/cikm{year}.org/pages?slug=proceedings"
                    if wordpress_layout else url
                ),
                "session": session,
            },
        }
        set_track(row,session,source="cikm_official_proceedings_session")
        rows.append(row)
    # A partial/template page is not an authoritative proceedings corpus. The
    # common validator below remains the sole completion gate for every venue.
    result_receipt = {
        **requests[0],
        "catalog_candidate_count": candidate_count,
        "catalog_parsed_count": len(rows),
        "layout": "wordpress_acm_toc" if wordpress_layout else "conference_proceedings",
    }
    if not rows or any(not abstract_is_real(row.get("abstract")) or not row.get("authors") for row in rows):
        return [], [result_receipt, *requests[1:]]
    return rows, [result_receipt, *requests[1:]]


def _official_sigir_program(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract the paper catalog and embedded abstracts from SIGIR's program PDF."""
    url = f"https://sigir{year}.org/SIGIR{year}_program.pdf"
    try:
        response = get(url, timeout=120, headers={"User-Agent": "Mozilla/5.0 (compatible; TASTE-Recommend-Papers/1.0)"})
        response.raise_for_status()
        if not response.content.startswith(b"%PDF"):
            return [], [receipt(response)]
        document = fitz.open(stream=response.content, filetype="pdf")
    except Exception:
        return [], []
    blocks: list[tuple[int, float, str, int]] = []
    try:
        for page_index, page in enumerate(document):
            page_blocks: list[tuple[int, float, str, int]] = []
            for block in page.get_text("blocks", sort=False):
                text = "\n".join(line.strip() for line in block[4].splitlines() if line.strip())
                if not text:
                    continue
                column = 0 if float(block[0]) < 290 else 1
                page_blocks.append((column, float(block[1]), text, page_index + 1))
            blocks.extend(sorted(page_blocks, key=lambda item: (item[0], item[1])))
    finally:
        document.close()
    track_pattern = re.compile(
        r"\[(Full|Short|Industry|Resource|Reproducibility|Demo|Low-Resource|Perspective|TOIS)\]\s*$",
        re.I,
    )
    headings: list[tuple[int, str, str, int]] = []
    candidate_count = 0
    for index, (_column, _top, text, page_number) in enumerate(blocks):
        flattened = clean(text)
        match = track_pattern.search(flattened)
        if not match:
            continue
        candidate_count += 1
        title = re.sub(r"^P\d+\s*[·.-]\s*","",clean(track_pattern.sub("", flattened)),flags=re.I)
        if not looks_like_title(title):
            # A heading can wrap across a column or page boundary. In that
            # layout the PDF puts ``Pnnn - <prefix>`` in a preceding block and
            # only ``<suffix> [Track]`` in this block.
            for _previous_column, _previous_top, previous_text, previous_page in reversed(
                blocks[max(0, index - 3):index]
            ):
                if previous_page not in {page_number, page_number - 1}:
                    continue
                prefix = re.match(r"^P\d+\s*[·.-]\s*(.+)$", clean(previous_text), re.I)
                if prefix:
                    joined = clean(f"{prefix.group(1)} {title}")
                    if looks_like_title(joined):
                        title = joined
                    break
        if looks_like_title(title):
            headings.append((index, title, match.group(1), page_number))
    rows: list[dict[str, Any]] = []
    for heading_index, (block_index, title, track, page_number) in enumerate(headings):
        end = headings[heading_index + 1][0] if heading_index + 1 < len(headings) else len(blocks)
        lines: list[str] = []
        for _column, _top, text, _page in blocks[block_index + 1:end]:
            lines.extend(line.strip() for line in text.splitlines() if line.strip())
        author_end = 0
        author_text = ""
        for line_index, line in enumerate(lines[:40]):
            author_text = clean(f"{author_text} {line}")
            if (
                "(" in author_text
                and author_text.count("(") == author_text.count(")")
                and re.search(r"\)\s*$", line)
                and not re.search(r"\)\s*;\s*$", line)
            ):
                author_end = line_index + 1
                break
        authors = [clean(part.split("(", 1)[0]) for part in author_text.split(";") if clean(part.split("(", 1)[0])]
        abstract_lines: list[str] = []
        for line in lines[author_end:]:
            if re.search(
                r"·\s*[^·]+\s*·\s*(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
                line,
                re.I,
            ):
                break
            if re.fullmatch(rf"(?:SIGIR\s*{year}|Program|\d+)", line, re.I):
                continue
            abstract_lines.append(line)
        abstract = clean(" ".join(abstract_lines))
        abstract = re.sub(r"^\\begin\{abstract\}\s*", "", abstract, flags=re.I)
        abstract = re.sub(r"\\end\{abstract\}\s*$", "", abstract, flags=re.I)
        abstract = re.split(
            r"\s+[A-Z][^.!?]{2,80}\s+·\s+[^·]{2,40}\s+·\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
            abstract,
            maxsplit=1,
            flags=re.I,
        )[0]
        row={
            "title": title,
            "abstract": abstract if abstract_is_real(abstract) else "",
            "authors": authors,
            "published": "",
            "year": year,
            "url": url,
            "pdf_url": "",
            "venue": "SIGIR",
            "categories": [track],
            "identifiers": {},
            "metadata": {"official_program_source": url, "program_page": page_number},
        }
        set_track(row,track,source="sigir_official_program_track")
        rows.append(row)
    # Reject a cover-only or malformed booklet; individual missing abstracts
    # remain eligible for the same exact-identity fallback used by all ACM rows.
    result_receipt = {**receipt(response), "catalog_candidate_count": candidate_count, "catalog_parsed_count": len(rows)}
    if not rows or len(rows) != candidate_count or not all(row.get("authors") for row in rows):
        return [], [result_receipt]
    return rows, [result_receipt]


def _official_sigir_final_catalog(year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read SIGIR's structured final program when that service is published."""
    base_url = f"https://sigir{year}.dei.unipd.it/detailed-program"
    try:
        papers_response = get(f"{base_url}/rest/papers", timeout=120)
        tracks_response = get(f"{base_url}/rest/tracks", timeout=60)
        if papers_response.status_code == 404 or tracks_response.status_code == 404:
            return [], [receipt(papers_response), receipt(tracks_response)]
        papers_response.raise_for_status()
        tracks_response.raise_for_status()
    except Exception:
        return [], []

    paper_entries = papers_response.json().get("resource-list") or []
    track_entries = tracks_response.json().get("resource-list") or []
    tracks = {
        int(item["track"]["id"]): item["track"]
        for item in track_entries
        if isinstance(item, dict)
        and isinstance(item.get("track"), dict)
        and str(item["track"].get("id") or "").isdigit()
    }
    paper_track_types = {
        "FULL", "TOIS", "SHORT", "RES_REPRO_SUB", "PERSPECTIVES",
        "LOW_RES", "DEMO", "DOCTORAL_CONS", "SIRIP",
    }
    track_labels = {
        "FULL": "Full",
        "TOIS": "TOIS",
        "SHORT": "Short",
        "PERSPECTIVES": "Perspective",
        "LOW_RES": "Low Resource",
        "DEMO": "Demo",
        "DOCTORAL_CONS": "Doctoral Consortium",
        "SIRIP": "Industry",
    }
    excluded = {"non_paper_track": 0, "non_paper_submission": 0, "test_entry": 0}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for wrapper in paper_entries:
        item = wrapper.get("paper") if isinstance(wrapper, dict) else None
        if not isinstance(item, dict):
            raise IncompleteCatalogError(f"SIGIR {year} final program contains a malformed paper entry")
        track_id = int(item.get("track_id") or 0)
        track = tracks.get(track_id) or {}
        track_type = clean(track.get("type")).upper()
        submission_id = clean(item.get("sheridan_id")).lower()
        title = clean(item.get("title"))
        abstract = clean(item.get("abstract"))
        if track_type in {"KEYNOTE", "KEYNOTES", "WORKSHOP", "WORKSHOPS", "TUTORIAL", "TUTORIALS", "SOCIAL", "BREAK"}:
            excluded["non_paper_track"] += 1
            continue
        if submission_id.startswith(("kn", "wk")):
            excluded["non_paper_submission"] += 1
            continue
        if submission_id.startswith("tst") and title.lower() == "test paper":
            excluded["test_entry"] += 1
            continue
        key = title_key(title)
        doi = clean(item.get("doi")).lower()
        if doi.startswith("110.1145/"):
            doi = doi[1:]
        if (
            not _valid_official_title(title)
            or not abstract_is_real(abstract)
            or not submission_id
            or not doi.startswith("10.")
            or not key
            or key in seen
        ):
            raise IncompleteCatalogError(
                f"SIGIR {year} final program has an incomplete or duplicate published paper: {title}"
            )
        seen.add(key)
        if track_type == "RES_REPRO_SUB":
            label = re.sub(r"\s+Papers$", "", clean(track.get("name")), flags=re.I)
        else:
            label = track_labels.get(track_type, clean(track.get("name")) or track_type or "Unspecified")
        detail_url = f"{base_url}/paper?paper={quote(clean(item.get('hashed_id')))}"
        row = {
            "title": title,
            "abstract": abstract,
            "authors": [],
            "published": "",
            "year": year,
            "url": detail_url,
            "pdf_url": f"https://dl.acm.org/doi/pdf/{doi}" if doi.startswith("10.1145/") else "",
            "venue": "SIGIR",
            "categories": [label],
            "identifiers": {"doi": doi, "submission_id": submission_id},
            "metadata": {
                "official_final_program_source": f"{base_url}/rest/papers",
                "official_track_id": track_id,
                "official_track_type": track_type,
                "track_classification": "known_paper_track" if track_type in paper_track_types else "unrecognized_paper_track",
            },
        }
        set_track(row, label, source="sigir_official_final_program_track")
        rows.append(row)

    program_receipt = {
        **receipt(papers_response),
        "catalog_candidate_count": len(rows),
        "catalog_parsed_count": len(rows),
        "program_entry_count": len(paper_entries),
        "excluded_program_entries": excluded,
    }
    tracks_receipt = {**receipt(tracks_response), "track_count": len(tracks)}
    return rows, [program_receipt, tracks_receipt]


def _merge_title_rows(
    primary: list[dict[str, Any]],
    enrichment: list[dict[str, Any]],
    *,
    allow_title_variants: bool = False,
    complete_author_min_similarity: float = 0.84,
    complete_author_only_min_count: int = 0,
    variant_author_identity: str = "set",
    one_to_one_enrichment: bool = False,
) -> list[dict[str, Any]]:
    by_title: dict[str, list[dict[str, Any]]] = {}
    for candidate in enrichment:
        key = title_key(candidate.get("title"))
        if key:
            by_title.setdefault(key, []).append(candidate)
    by_doi = {
        clean((row.get("identifiers") or {}).get("doi")).lower(): row
        for row in enrichment
        if clean((row.get("identifiers") or {}).get("doi"))
    }
    used_enrichment: set[str] = set()

    def enrichment_key(candidate: dict[str, Any]) -> str:
        doi = clean((candidate.get("identifiers") or {}).get("doi")).lower()
        return f"doi:{doi}" if doi else f"title:{title_key(candidate.get('title'))}"

    def compatible(row: dict[str, Any], candidate: dict[str, Any]) -> bool:
        row_doi = clean((row.get("identifiers") or {}).get("doi")).lower()
        candidate_doi = clean((candidate.get("identifiers") or {}).get("doi")).lower()
        if row_doi and candidate_doi:
            return row_doi == candidate_doi
        expected = _author_family_tokens(row.get("authors"))
        observed = _author_family_tokens(candidate.get("authors"))
        if expected and observed:
            minimum_overlap = 1 if min(len(expected), len(observed)) == 1 else 2
            return len(expected & observed) >= minimum_overlap
        return True

    out: list[dict[str, Any]] = []
    for row in primary:
        # Stable identifiers take precedence over a possibly non-unique title.
        row_doi = clean((row.get("identifiers") or {}).get("doi")).lower()
        match = by_doi.get(row_doi) if row_doi else None
        if match is not None and one_to_one_enrichment and enrichment_key(match) in used_enrichment:
            match = None
        if match is None:
            title_candidates = [
                candidate for candidate in by_title.get(title_key(row.get("title")), [])
                if compatible(row, candidate)
                and (not one_to_one_enrichment or enrichment_key(candidate) not in used_enrichment)
            ]
            identities = {enrichment_key(candidate) for candidate in title_candidates}
            if len(identities) == 1:
                match = max(title_candidates, key=lambda candidate: len(clean(candidate.get("abstract"))))
        variant_audit = None
        if match is not None and row_doi and title_key(match.get("title")) != title_key(row.get("title")):
            variant_audit = {
                "source": "official_title_variant_to_dblp_acm_doi",
                "official_title": clean(row.get("title")),
                "registered_title": clean(match.get("title")),
                "identity_gate": "exact_doi",
            }
        if match is None and allow_title_variants:
            if variant_author_identity == "normalized_multiset":
                expected_authors = _author_family_counts(row.get("authors"))
            else:
                expected_authors = _author_family_tokens(row.get("authors"))
            candidates = []
            for candidate in enrichment:
                if not compatible(row, candidate):
                    continue
                if one_to_one_enrichment and enrichment_key(candidate) in used_enrichment:
                    continue
                if variant_author_identity == "normalized_multiset":
                    candidate_authors = _author_family_counts(candidate.get("authors"))
                    expected_count = sum(expected_authors.values())
                    candidate_count = sum(candidate_authors.values())
                    author_overlap = sum(
                        min(expected_authors.get(key, 0), candidate_authors.get(key, 0))
                        for key in expected_authors
                    )
                else:
                    candidate_authors = _author_family_tokens(candidate.get("authors"))
                    expected_count = len(expected_authors)
                    candidate_count = len(candidate_authors)
                    author_overlap = len(expected_authors & candidate_authors)
                required_overlap = 1 if min(expected_count, candidate_count) == 1 else 2
                complete_author_match = expected_count >= 2 and expected_authors == candidate_authors
                normalized_title = title_key(row.get("title"))
                candidate_title = title_key(candidate.get("title"))
                complete_author_prefix_match = bool(
                    variant_author_identity == "normalized_multiset"
                    and expected_count >= 1
                    and expected_authors == candidate_authors
                    and min(len(normalized_title), len(candidate_title)) >= 12
                    and (
                        normalized_title.startswith(candidate_title)
                        or candidate_title.startswith(normalized_title)
                    )
                )
                complete_author_only_match = (
                    complete_author_only_min_count > 0
                    and complete_author_match
                    and expected_count >= complete_author_only_min_count
                )
                minimum_similarity = complete_author_min_similarity if complete_author_match else 0.92
                similarity = SequenceMatcher(
                    None,
                    title_key(row.get("title")),
                    title_key(candidate.get("title")),
                ).ratio()
                if (
                    (
                        similarity >= minimum_similarity
                        or complete_author_only_match
                        or complete_author_prefix_match
                    )
                    and author_overlap >= required_overlap
                    and clean((candidate.get("identifiers") or {}).get("doi")).lower().startswith("10.1145/")
                ):
                    candidates.append((
                        candidate,
                        similarity,
                        required_overlap,
                        minimum_similarity,
                        complete_author_only_match,
                        complete_author_prefix_match,
                    ))
            if len(candidates) == 1:
                match, similarity, required_overlap, minimum_similarity, complete_author_only_match, complete_author_prefix_match = candidates[0]
                variant_audit = {
                    "source": "official_title_variant_to_dblp_acm_doi",
                    "official_title": clean(row.get("title")),
                    "registered_title": clean(match.get("title")),
                    "similarity": round(similarity, 6),
                    "minimum_similarity": minimum_similarity,
                    "required_author_overlap": required_overlap,
                    "complete_author_only_match": complete_author_only_match,
                    "complete_author_prefix_match": complete_author_prefix_match,
                    "identity_gate": (
                        "unique_complete_author_set_and_acm_doi"
                        if complete_author_only_match else
                        "title_prefix_complete_author_set_and_acm_doi"
                        if complete_author_prefix_match else
                        "unique_title_similarity_author_identity_and_acm_doi"
                    ),
                }
            elif (
                variant_author_identity == "normalized_multiset"
                and complete_author_only_min_count > 0
                and candidates
                and all(item[4] for item in candidates)
            ):
                ranked = sorted(candidates, key=lambda item: item[1], reverse=True)
                best = ranked[0]
                runner_up_similarity = ranked[1][1] if len(ranked) > 1 else 0.0
                if best[1] >= 0.60 and best[1] - runner_up_similarity >= 0.15:
                    match, similarity, required_overlap, minimum_similarity, complete_author_only_match, complete_author_prefix_match = best
                    variant_audit = {
                        "source": "official_title_variant_to_dblp_acm_doi",
                        "official_title": clean(row.get("title")),
                        "registered_title": clean(match.get("title")),
                        "similarity": round(similarity, 6),
                        "minimum_similarity": minimum_similarity,
                        "required_author_overlap": required_overlap,
                        "complete_author_only_match": complete_author_only_match,
                        "complete_author_prefix_match": complete_author_prefix_match,
                        "identity_gate": "unique_complete_author_set_title_margin_and_acm_doi",
                        "candidate_count_before_tiebreak": len(candidates),
                        "runner_up_similarity": round(runner_up_similarity, 6),
                    }
        if match:
            if one_to_one_enrichment:
                used_enrichment.add(enrichment_key(match))
            for key in ("authors", "url", "pdf_url", "abstract"):
                if not row.get(key) and match.get(key):
                    row[key] = match[key]
            identifiers = row.setdefault("identifiers", {})
            identifiers.update({key: value for key, value in (match.get("identifiers") or {}).items() if value and not identifiers.get(key)})
            metadata = row.setdefault("metadata", {})
            for key, value in (match.get("metadata") or {}).items():
                if value and not metadata.get(key):
                    metadata[key] = value
            if variant_audit is not None:
                row["metadata"]["official_title_variant_match"] = variant_audit
        out.append(row)
    return out


def sigir_official_catalog(year: int):
    final_rows, final_receipts = _official_sigir_final_catalog(year)
    if final_rows:
        accepted_rows, accepted_receipts = _official_sigir_title_seed(year)
        if accepted_rows:
            final_rows = _merge_title_rows(final_rows, accepted_rows)
        accepted_enrichment_receipts = []
        for item in accepted_receipts:
            audit = dict(item)
            if "catalog_candidate_count" in audit:
                audit["enrichment_candidate_count"] = audit.pop("catalog_candidate_count")
            if "catalog_parsed_count" in audit:
                audit["enrichment_parsed_count"] = audit.pop("catalog_parsed_count")
            audit["role"] = "preliminary_title_and_author_enrichment"
            accepted_enrichment_receipts.append(audit)
        return final_rows, [*final_receipts, *accepted_enrichment_receipts]
    if year == 2021:
        rows, receipts = _official_sigir_title_seed(year)
        if rows:
            return rows, receipts
    rows, receipts = _official_sigir_program(year)
    if rows:
        return rows, receipts
    return _official_sigir_title_seed(year)


def cikm_complete_catalog(year: int):
    return _official_cikm_proceedings(year)


def cikm_official_catalog(year: int):
    return _official_cikm_title_seed(year)


def www_official_catalog(year: int):
    return _official_www_title_seed(year)


def fetch_acm_venue(
    spec: dict[str, Any],
    *,
    venue_name: str,
    dblp_template: str,
    count_unique_official_candidates: bool = False,
    official_catalog_fetcher: Callable[[int], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
    complete_catalog_fetcher: Callable[[int], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
    official_route_count: int = 0,
    retain_official_route_errors: bool = False,
    official_evidence_kind: str = "official_title_pool",
    official_candidate_count_field: str = "catalog_candidate_count",
    final_proof: str = "official_accepted_pool_merged_with_dblp_and_taste_indexed_abstract_enrichment",
    historical_index_fallback: bool = False,
    dblp_filename_prefix: str = "",
    allow_official_title_variants: bool = False,
    complete_author_min_similarity: float = 0.84,
    complete_author_only_min_count: int = 0,
    variant_author_identity: str = "set",
    one_to_one_enrichment: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    venue_id = clean(spec.get("venue_id")).lower()
    venue = clean(venue_name)
    year = int(spec["years"][0])
    if complete_catalog_fetcher is not None:
        proceedings_rows, proceedings_receipts = complete_catalog_fetcher(year)
        if proceedings_rows:
            discovered_count = int(proceedings_receipts[0].get("catalog_candidate_count") or 0)
            result_rows, details = finish(
                spec,
                proceedings_rows,
                adapter=f"{venue_id}_official_proceedings",
                requests=proceedings_receipts,
                proof=proceedings_receipts[0].get("exhaustion_proof") or f"official_{venue_id}_proceedings_page_exhausted_with_embedded_abstracts",
                discovered_count=discovered_count,
            )
            details.update({
                "official_proceedings_count": discovered_count,
                "official_title_pool_count": discovered_count,
                "checkpoint_mode": "not_needed_official_embedded_abstracts",
                "catalog_completion_evidence": {
                    "kind": proceedings_receipts[0].get("completion_evidence_kind") or "official_embedded_abstract_proceedings",
                    "channel": venue_id,
                    "year": year,
                    "observed_count": discovered_count,
                    "source_candidate_count": discovered_count,
                },
            })
            if proceedings_receipts[0].get("coverage_scope"):details["coverage_scope"]=proceedings_receipts[0]["coverage_scope"]
            return result_rows, details
    if official_catalog_fetcher is None:
        raise ValueError(f"{venue_id} must provide its own official catalog fetcher")
    official_rows, official_receipts = official_catalog_fetcher(year)
    try:
        if official_rows and all(clean((row.get("identifiers") or {}).get("doi")) and row.get("authors") for row in official_rows):
            urls, index_receipts = [], []
        else:
            urls, index_receipts = _dblp_year_xml_urls(
                venue_id, year, dblp_template, filename_prefix=dblp_filename_prefix
            )
    except ServiceRequestDeferred as exc:
        # DBLP is optional enrichment when the official catalog defines the pool.
        # Preserve the challenge as an acquisition gap when no primary pool exists.
        if not official_rows:
            raise
        urls, index_receipts = [], [{"source": "dblp", "error_type": type(exc).__name__, "error": str(exc)}]
    if not urls and not official_rows:
        expected_official_routes = official_route_count
        if (
            expected_official_routes
            and len(official_receipts) == expected_official_routes
            and all(item.get("status_code") == 404 for item in official_receipts)
        ):
            raise AuthoritativeEmptyCatalog(
                f"{venue} has no published official catalog for {year}"
            )
        route_summary = [
            {
                "status_code": item.get("status_code"),
                "error_type": item.get("error_type"),
            }
            for item in official_receipts
        ] if retain_official_route_errors else []
        raise IncompleteCatalogError(
            f"{venue} official catalog routes did not prove absence and DBLP has no {year} entry"
            + (f"; official_route_results={route_summary}" if route_summary else "")
        )
    rows = []
    requests = [*index_receipts, *official_receipts]
    seen = set()
    for url in urls:
        response = get(url, timeout=120)
        requests.append(receipt(response))
        response.raise_for_status()
        root = ET.fromstring(response.content)
        for record in root.iter("inproceedings"):
            if clean(record.findtext("year")) not in {"", str(year)}:
                continue
            node = record.find("title")
            title = clean("".join(node.itertext()) if node is not None else "")
            key = title_key(title)
            if not looks_like_title(title) or key in seen:
                continue
            seen.add(key)
            authors = [clean("".join(a.itertext())) for a in record.findall("author")]
            ee = [clean("".join(n.itertext())) for n in record.findall("ee")]
            doi = ""
            for value in ee:
                match = re.search(r"doi\.org/(10\.\d{4,9}/[^\s]+)", value, re.I)
                if match:
                    doi = match.group(1).rstrip(".,)")
                    break
            rows.append({"title": title, "abstract": "", "authors": authors, "published": "", "year": year, "url": next((value for value in ee if value), ""), "pdf_url": next((value for value in ee if re.search(r"\.pdf(?:$|[?#])", value, re.I)), ""), "venue": venue, "categories": [], "identifiers": {"doi": doi, "dblp_key": clean(record.attrib.get("key"))}, "metadata": {"dblp_seed_url": url, "seed_only": True}})
    dblp_seed_count = len(rows)
    if official_rows:
        official_keys = {title_key(row.get("title")) for row in official_rows}
        # The official directory defines the corpus. DBLP may enrich exact
        # matches but cannot silently append rows outside that directory.
        rows = _merge_title_rows(
            official_rows,
            rows,
            allow_title_variants=allow_official_title_variants,
            complete_author_min_similarity=complete_author_min_similarity,
            complete_author_only_min_count=complete_author_only_min_count,
            variant_author_identity=variant_author_identity,
            one_to_one_enrichment=one_to_one_enrichment,
        )
        for row in rows:
            row.setdefault("metadata", {})["official_title_pool_observed"] = (
                title_key(row.get("title")) in official_keys
            )
    if official_rows:
        candidate_count_field = official_candidate_count_field
        source_candidate_count = max(
            (int(item.get(candidate_count_field) or 0) for item in official_receipts),
            default=0,
        )
        if source_candidate_count != len(official_rows):
            raise IncompleteCatalogError(
                f"{venue} official title pool exposed {source_candidate_count} paper containers "
                f"but parsed {len(official_rows)} unique rows"
            )
        completion_evidence = {
            "kind": official_evidence_kind,
            "channel": venue_id,
            "year": year,
            "observed_count": len(official_rows),
            "source_candidate_count": source_candidate_count,
            "source_candidate_count_kind": (
                "unique_official_paper_identity"
                if count_unique_official_candidates
                else "official_catalog_container"
            ),
        }
    elif historical_index_fallback and rows and year < datetime.now(timezone.utc).year:
        # Closed historical conference sites are sometimes retired.  The
        # published ACM DOI-bound DBLP proceedings index is then the only
        # deterministic corpus locator; keep this opt-in and record it as
        # historical evidence instead of silently treating an index as current
        # official acceptance data.
        index_candidate_count = len(rows)
        rows = [
            row for row in rows
            if clean((row.get("identifiers") or {}).get("doi")).lower().startswith("10.1145/")
        ]
        if not rows:
            raise IncompleteCatalogError(
                f"{venue} {year} historical proceedings index exposes no ACM DOI-bound records"
            )
        for row in rows:
            row.setdefault("metadata", {})["historical_proceedings_index"] = "dblp_acm_doi_bound"
            set_track(row, "Proceedings", source="historical_dblp_acm_proceedings")
        completion_evidence = {
            "kind": "historical_acm_dblp_proceedings",
            "channel": venue_id,
            "year": year,
            "observed_count": len(rows),
            "source_candidate_count": len(rows),
            "source_candidate_count_kind": "dblp_acm_doi_bound_proceedings",
            "historical_index_candidate_count": index_candidate_count,
            "excluded_non_acm_record_count": index_candidate_count - len(rows),
        }
        official_rows = rows
    else:
        raise IncompleteCatalogError(
            f"{venue} {year} has no structured official catalog evidence"
        )
    discovered_count = len(rows)
    preliminary_candidate_count = discovered_count
    www_detail_stats: dict[str, int] | None = None
    www_publication_exclusions: list[dict[str, str]] = []
    restored_checkpoints = _restore_acm_checkpoints(venue_id, venue, year, rows)
    _batch_local_arxiv_enrich(rows)
    for row in rows:
        if not abstract_is_real(row.get("abstract")) or not row.get("authors"):
            _crossref_enrich(row,allow_title_variants=allow_official_title_variants,
                             complete_author_min_similarity=complete_author_min_similarity,
                             complete_author_only_min_count=complete_author_only_min_count)
            _save_acm_checkpoint(venue_id, year, row)
    # TASTE permits indexed abstract enrichment for ACM venues, but never accepts
    # the DBLP title seed by itself as a verified cache.
    _batch_openalex_enrich(rows)
    _batch_semantic_scholar_enrich(
        rows,
        max_wait_seconds=45.0 if venue_id == "www" else 15.0,
        accept_exact_doi_title_variants=venue_id in {"cikm", "kdd", "sigir", "www"},
    )
    _batch_openaire_enrich(rows)
    chatpaper_stats = _chatpaper_enrich(rows, venue_id, venue, year)
    # ChatPaper venue pages resolve many current-year ACM titles in a handful
    # of requests.  Run that high-yield exact-title source before OpenAIRE's
    # five-title search so one conference cannot consume the anonymous
    # 60-request hourly allowance on records the venue page already contains.
    _batch_openaire_title_enrich(rows)
    batch_arxiv_stats = _batch_remote_arxiv_enrich(rows)
    for row in rows:
        _save_acm_checkpoint(venue_id, year, row)
    _write_acm_progress(venue_id, year, rows, "batch_index_enrichment")
    missing_rows = [row for row in rows if not abstract_is_real(row.get("abstract"))]
    # Earlier batch work may outlast a short anonymous-service cooldown. Retry
    # only the remaining DOI-bound rows before starting costlier per-PDF work.
    _batch_semantic_scholar_enrich(
        missing_rows,
        max_wait_seconds=45.0 if venue_id == "www" else 15.0,
        accept_exact_doi_title_variants=venue_id in {"cikm", "kdd", "sigir", "www"},
    )
    for row in missing_rows:
        _save_acm_checkpoint(venue_id, year, row)
    _write_acm_progress(venue_id, year, rows, "batch_retry_enrichment")
    missing_rows = [row for row in rows if not abstract_is_real(row.get("abstract"))]
    # The shared ACM resolver handles a direct-service cooldown by continuing
    # through its exact-source viewer route.
    for row in list(missing_rows):
        _try_acm_pdf_abstract(row)
        _save_acm_checkpoint(venue_id, year, row)
        _write_acm_progress(venue_id, year, rows, "acm_pdf_enrichment")
    missing_rows = [row for row in rows if not abstract_is_real(row.get("abstract"))]
    # A long OpenAlex/OpenAIRE cooldown must not abort the source while other
    # independent exact-identity routes (Semantic Scholar, HAL, arXiv, public
    # PDFs) remain usable.  Each fallback below checks its own channel budget
    # and skips only the unavailable service, so continuing is bounded and
    # resumable rather than expanding the cooled-down request queue.
    arxiv_attempts = 0
    before_by_title = {
        title_key(row.get("title")): sum(
            item.get("source") == "arxiv_title_match_for_acm"
            for item in row.setdefault("metadata", {}).setdefault("indexed_enrichment", [])
        )
        for row in missing_rows
    }
    with ThreadPoolExecutor(max_workers=max(1, min(worker_count(spec, 8), len(missing_rows)))) as pool:
        futures = {pool.submit(_indexed_enrich, row, allow_remote_arxiv=True): row for row in missing_rows}
        for future in as_completed(futures):
            row = futures[future]
            future.result()
            after = sum(
                item.get("source") == "arxiv_title_match_for_acm"
                and item.get("status") != "skipped_run_request_budget"
                for item in row["metadata"]["indexed_enrichment"]
            )
            arxiv_attempts += max(0, after - before_by_title[title_key(row.get("title"))])
            _save_acm_checkpoint(venue_id, year, row)
            _write_acm_progress(venue_id, year, rows, "indexed_fallback_enrichment")
    if venue_id == "www":
        missing_rows = [row for row in rows if not abstract_is_real(row.get("abstract"))]
        www_detail_stats = {
            "translated_detail_attempted": 0,
            "translated_detail_abstracts_filled": 0,
            "official_not_found": 0,
            "abstract_unavailable_verified": 0,
        }
        www_detail_stats["translated_detail_attempted"] = len(missing_rows)
        outcomes: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(2, len(missing_rows)))) as pool:
            futures = {pool.submit(_try_www_acm_translated_detail, row): row for row in missing_rows}
            for future in as_completed(futures):
                row = futures[future]
                outcome = future.result()
                outcomes[title_key(row.get("title"))] = outcome
                if outcome == "abstract_extracted":
                    www_detail_stats["translated_detail_abstracts_filled"] += 1
                elif outcome == "official_not_found":
                    www_detail_stats["official_not_found"] += 1
                _save_acm_checkpoint(venue_id, year, row)
                _write_acm_progress(venue_id, year, rows, "www_acm_official_detail_enrichment")
        excluded_keys = {
            title_key(row.get("title"))
            for row in rows
            if (
                outcomes.get(title_key(row.get("title"))) == "official_not_found"
                or row.get("metadata", {}).get("www_acm_detail_status") == "official_not_found"
            )
            and (
                (
                    clean(row.get("track")) == "Workshop"
                    and row.get("metadata", {}).get("www_final_workshop_title_present") is False
                )
                or (
                    clean(row.get("track")) == "Short Papers"
                    and row.get("metadata", {}).get("www_final_short_title_present") is False
                )
            )
        }
        if excluded_keys:
            for row in rows:
                if title_key(row.get("title")) in excluded_keys:
                    www_publication_exclusions.append({
                        "title": clean(row.get("title")),
                        "doi": clean((row.get("identifiers") or {}).get("doi")),
                        "reason": "absent_from_final_track_list_and_acm_detail_404",
                    })
            rows = [row for row in rows if title_key(row.get("title")) not in excluded_keys]
            official_rows = [
                row for row in official_rows
                if title_key(row.get("title")) not in excluded_keys
            ]
            discovered_count = len(rows)
            completion_evidence.update({
                "observed_count": discovered_count,
                "source_candidate_count": discovered_count,
                "source_candidate_count_kind": "final_published_paper_identity",
                "preliminary_program_candidate_count": preliminary_candidate_count,
                "nonpublished_program_exclusion_count": len(excluded_keys),
            })
        for row in rows:
            if _mark_www_abstract_unavailable(row):
                www_detail_stats["abstract_unavailable_verified"] += 1
                _save_acm_checkpoint(venue_id, year, row)
        _write_acm_progress(venue_id, year, rows, "www_acm_official_detail_enrichment")
        for row in rows:
            doi = clean((row.get("identifiers") or {}).get("doi")).lower()
            if not doi.startswith("10.1145/"):
                continue
            official_pdf_url = f"https://dl.acm.org/doi/pdf/{doi}"
            row["pdf_url"] = clean(row.get("pdf_url")) or official_pdf_url
            row.setdefault("metadata", {})["pdf_url"] = google_docs_viewer_url(official_pdf_url)
    proof = final_proof
    result_rows, details = finish(
        spec,
        rows,
        adapter=f"{venue_id}_acm_enriched",
        requests=requests,
        proof=proof,
        discovered_count=discovered_count,
    )
    details.update({
        "official_title_pool_count": len(official_rows),
        "dblp_seed_count": dblp_seed_count,
        "restored_checkpoints": restored_checkpoints,
        "checkpoint_mode": "per_paper_resumable",
        "catalog_completion_evidence": completion_evidence,
        "chatpaper_abstract_enrichment": chatpaper_stats,
        "batch_arxiv_abstract_enrichment": batch_arxiv_stats,
        "remote_arxiv_fallback_attempts": batch_arxiv_stats["attempted"] + arxiv_attempts,
        "remote_arxiv_fallback_coverage": "all_remaining_rows",
    })
    if completion_evidence["kind"] in {"historical_acm_dblp_proceedings", "crossref_registered_proceedings"}:
        # Exhausting an index does not prove that all publisher records were
        # indexed. Preserve useful records with their actual coverage boundary.
        details.update({
            "status": "partial", "complete_catalog": False,
            "coverage_scope": "DOI-bound secondary-index proceedings snapshot; publisher catalog coverage unverified",
            "publisher_catalog_complete": False,
        })
    if www_detail_stats is not None:
        details.update({
            "www_acm_official_detail_enrichment": www_detail_stats,
            "www_nonpublished_program_exclusions": www_publication_exclusions,
        })
    return result_rows, details
