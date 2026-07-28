from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from .runtime import clean


FALLBACK_ROUTE_KINDS = {
    "metadata_pdf": (),
    "openaire_repository": ("openaire_repository_exact_title_pdf",),
    "openalex_doi": ("openalex_best_oa_pdf", "openalex_primary_pdf"),
    "unpaywall_doi": ("unpaywall_pdf",),
    "semantic_scholar_title": (
        "semantic_scholar_exact_title_pdf",
        "semantic_scholar_arxiv_pdf",
    ),
    "hal_title": ("hal_exact_title_pdf",),
    "arxiv_title": ("arxiv_exact_title_pdf",),
    "chatpaper_openreview": (
        "chatpaper_openreview_cached_pdf_exact_note_id",
    ),
    "openreview_authenticated": ("openreview_authenticated_attachment",),
}


def fallback_candidate_kinds(
    channel_id: str,
    routes: Iterable[str],
) -> set[str]:
    kinds: set[str] = set()
    for route in routes:
        if route not in FALLBACK_ROUTE_KINDS:
            raise ValueError(f"{channel_id} declares unknown full-text fallback route: {route}")
        if route == "metadata_pdf":
            kinds.add(f"{channel_id}_metadata_pdf")
        kinds.update(FALLBACK_ROUTE_KINDS[route])
    return kinds


def _identifiers(paper: dict[str, Any]) -> dict[str, Any]:
    value = paper.get("identifiers")
    return value if isinstance(value, dict) else {}


def identifier(paper: dict[str, Any], name: str) -> str:
    return clean(_identifiers(paper).get(name) or paper.get(name)).lower()


def paper_blob(paper: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return " ".join(clean(value).lower() for value in (
        paper.get("url"), paper.get("pdf_url"), metadata.get("url"), metadata.get("pdf_url"),
    ))


def owner_matcher(
    channel_id: str,
    *,
    hosts: Iterable[str] = (),
    path_markers: Iterable[str] = (),
    venue_tokens: Iterable[str] = (),
):
    expected_hosts = tuple(clean(value).lower() for value in hosts if clean(value))
    expected_markers = tuple(clean(value).lower() for value in path_markers if clean(value))
    expected_venues = {channel_id, *(clean(value).lower() for value in venue_tokens if clean(value))}

    def matches(paper: dict[str, Any]) -> bool:
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        explicit = " ".join(clean(value).lower() for value in (
            paper.get("channel"), paper.get("venue_id"), paper.get("venue"), paper.get("source"),
            metadata.get("venue_id"), metadata.get("venue"),
        ))
        if any(re.sub(r"[^a-z0-9]+", "", token) == re.sub(r"[^a-z0-9]+", "", channel_id) for token in explicit.split()):
            return True
        if any(token and token in explicit for token in expected_venues):
            return True
        blob = paper_blob(paper)
        host_match = any(host in blob for host in expected_hosts)
        marker_match = not expected_markers or any(marker in blob for marker in expected_markers)
        return host_match and marker_match

    return matches


def conference_html_policy(_paper: dict[str, Any], _url: str) -> tuple[bool, str]:
    return False, "conference_detail_page_is_not_full_text"


def arxiv_html_policy(_paper: dict[str, Any], _url: str) -> tuple[bool, str]:
    return False, "arxiv_abstract_page_is_not_full_text"


def article_html_policy(_paper: dict[str, Any], url: str) -> tuple[bool, str]:
    lowered = clean(url).lower()
    if re.search(r"/(?:poster|abstract)(?:/|[-_.])|openreview\.net/forum", lowered):
        return False, "abstract_page_is_not_full_text"
    return True, ""


def channel_identity(
    channel_id: str,
    paper: dict[str, Any],
    *,
    primary_identifiers: Iterable[str],
) -> dict[str, str]:
    values = {
        name: identifier(paper, name)
        for name in primary_identifiers
        if identifier(paper, name)
    }
    if not values:
        title = re.sub(r"[^a-z0-9]+", "", clean(paper.get("title")).lower())
        authors = paper.get("authors") if isinstance(paper.get("authors"), list) else []
        first_author = re.sub(r"[^a-z0-9]+", "", clean(authors[0] if authors else "").lower())
        year = clean(paper.get("year") or str(paper.get("published") or "")[:4])
        values = {"title": title, "first_author": first_author, "year": year}
    return {"channel": channel_id, **values}


def channel_aliases(
    channel_id: str,
    paper: dict[str, Any],
    *,
    primary_identifiers: Iterable[str],
) -> list[str]:
    aliases = []
    for name in primary_identifiers:
        value = identifier(paper, name)
        if value:
            aliases.append(f"channel:{channel_id}|{name}:{value}")
    for name in ("url", "pdf_url"):
        value = clean(paper.get(name))
        if value:
            aliases.append(f"channel:{channel_id}|{name}:{value}")
    title = re.sub(r"[^a-z0-9]+", "", clean(paper.get("title")).lower())
    authors = paper.get("authors") if isinstance(paper.get("authors"), list) else []
    first_author = re.sub(r"[^a-z0-9]+", "", clean(authors[0] if authors else "").lower())
    year = clean(paper.get("year") or str(paper.get("published") or "")[:4])
    if title:
        aliases.append(f"channel:{channel_id}|title:{title}|author:{first_author}|year:{year}")
    return list(dict.fromkeys(aliases))


def channel_cache_matcher(
    channel_id: str,
    *,
    primary_identifiers: Iterable[str],
):
    identifier_names = tuple(primary_identifiers)

    def matches(paper: dict[str, Any], cached_paper: dict[str, Any]) -> bool:
        for name in identifier_names:
            wanted = identifier(paper, name)
            cached = identifier(cached_paper, name)
            if wanted and cached and wanted != cached:
                return False
        wanted_aliases = set(channel_aliases(
            channel_id,
            paper,
            primary_identifiers=identifier_names,
        ))
        cached_aliases = set(channel_aliases(
            channel_id,
            cached_paper,
            primary_identifiers=identifier_names,
        ))
        return bool(wanted_aliases & cached_aliases)

    return matches


def _title_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean(value).lower())


def _author_families(value: Any) -> set[str]:
    names = value if isinstance(value, list) else []
    families = set()
    for name in names:
        parts = re.findall(r"[A-Za-z][A-Za-z-]+", clean(name).lower())
        if parts:
            families.add(parts[-1])
    return families


def _fallback_evidence_ok(
    paper: dict[str, Any],
    attempt: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    evidence = attempt.get("identity_evidence")
    if not isinstance(evidence, dict):
        return False, {"reason": "missing_structured_identity_evidence"}
    evidence_type = clean(evidence.get("type")).lower()
    identifiers = _identifiers(paper)

    if evidence_type == "metadata_locator":
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        expected_urls = {
            clean(paper.get("pdf_url")),
            clean(metadata.get("pdf_url")),
        }
        observed = clean(attempt.get("requested_url") or attempt.get("url"))
        accepted = bool(observed and observed in expected_urls)
        return accepted, {"type": evidence_type, "locator_match": accepted}

    if evidence_type == "metadata_exact_identity":
        metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
        repository_urls = metadata.get("openaire_repository_urls")
        repository_urls = repository_urls if isinstance(repository_urls, list) else []
        expected_urls = {
            clean(value)
            for value in repository_urls
            if clean(value)
        }
        source_url = clean(evidence.get("source_url"))
        title_match = _title_key(evidence.get("title")) == _title_key(paper.get("title"))
        accepted = bool(source_url in expected_urls and title_match)
        return accepted, {
            "type": evidence_type,
            "source_locator_match": source_url in expected_urls,
            "title_match": title_match,
        }

    if evidence_type == "doi":
        expected = clean(identifiers.get("doi") or paper.get("doi")).lower()
        observed = clean(evidence.get("doi")).lower()
        accepted = bool(expected and observed == expected)
        return accepted, {
            "type": evidence_type,
            "expected_doi": expected,
            "doi_match": accepted,
        }

    if evidence_type == "openreview_id":
        expected = clean(
            identifiers.get("openreview_id") or paper.get("openreview_id")
        )
        observed = clean(evidence.get("openreview_id"))
        accepted = bool(expected and observed == expected)
        return accepted, {
            "type": evidence_type,
            "openreview_id_match": accepted,
        }

    if evidence_type == "title_authors":
        title_match = _title_key(evidence.get("title")) == _title_key(paper.get("title"))
        expected_authors = _author_families(paper.get("authors"))
        observed_authors = _author_families(evidence.get("authors"))
        author_overlap = len(expected_authors & observed_authors)
        expected_doi = clean(identifiers.get("doi") or paper.get("doi")).lower()
        observed_doi = clean(evidence.get("doi")).lower()
        doi_conflict = bool(expected_doi and observed_doi and expected_doi != observed_doi)
        accepted = bool(
            title_match
            and not doi_conflict
            and (not expected_authors or author_overlap >= 1)
        )
        return accepted, {
            "type": evidence_type,
            "title_match": title_match,
            "author_family_overlap": author_overlap,
            "doi_conflict": doi_conflict,
        }

    if evidence_type == "arxiv_identity":
        match = clean(evidence.get("match")).lower()
        expected_doi = clean(identifiers.get("doi") or paper.get("doi")).lower()
        observed_doi = clean(evidence.get("doi")).lower()
        doi_match = bool(expected_doi and observed_doi == expected_doi)
        doi_conflict = bool(expected_doi and observed_doi and not doi_match)
        title_match = _title_key(evidence.get("title")) == _title_key(paper.get("title"))
        expected_authors = _author_families(paper.get("authors"))
        observed_authors = _author_families(evidence.get("authors"))
        author_overlap = len(expected_authors & observed_authors)
        versioned_id = clean(evidence.get("arxiv_versioned_id")).lower()
        requested = urlparse(unquote(clean(attempt.get("requested_url") or attempt.get("url"))))
        observed_id = (
            requested.path.split("/pdf/", 1)[1].removesuffix(".pdf").rstrip("/").lower()
            if "/pdf/" in requested.path else ""
        )
        locator_match = bool(
            versioned_id
            and observed_id == versioned_id
            and (requested.netloc.lower() == "arxiv.org" or requested.netloc.lower().endswith(".arxiv.org"))
        )
        match_evidence = bool(
            (match == "exact_doi" and doi_match)
            or (match == "exact_title_authors" and title_match)
            or (
                match == "abstract_authors"
                and float(evidence.get("abstract_token_coverage") or 0) >= 0.8
                and float(evidence.get("author_family_coverage") or 0) >= 0.6
                and int(evidence.get("author_family_overlap") or 0) >= 2
            )
        )
        retitled_identity = bool(
            (match == "exact_doi" and doi_match)
            or (match == "abstract_authors" and match_evidence)
        )
        accepted = bool(
            clean(attempt.get("delegated_channel")).lower() == "arxiv"
            and locator_match
            and author_overlap >= 1
            and not doi_conflict
            and match_evidence
        )
        return accepted, {
            "type": evidence_type,
            "match": match,
            "delegated_channel_match": clean(attempt.get("delegated_channel")).lower() == "arxiv",
            "versioned_locator_match": locator_match,
            "title_match": title_match,
            "author_family_overlap": author_overlap,
            "doi_match": doi_match,
            "doi_conflict": doi_conflict,
            "exact_doi_identity": bool(match == "exact_doi" and doi_match),
            "retitled_identity": retitled_identity,
        }

    return False, {"reason": "unknown_identity_evidence_type", "type": evidence_type}


def identity_validator(
    channel_id: str,
    *,
    identifiers: Iterable[str],
    official_hosts: Iterable[str],
    official_candidate_kinds: Iterable[str],
    official_url_patterns: Iterable[str] = (),
    required_official_identifiers: Iterable[str] = (),
    fallback_routes: Iterable[str] = (),
    require_all_identifiers: bool = False,
):
    identifier_names = tuple(identifiers)
    hosts = tuple(clean(value).lower() for value in official_hosts if clean(value))
    official_kinds = tuple(
        clean(value).lower() for value in official_candidate_kinds if clean(value)
    )
    required_official_names = tuple(
        clean(value) for value in required_official_identifiers if clean(value)
    )
    url_patterns = tuple(clean(value) for value in official_url_patterns if clean(value))
    routes = tuple(clean(value).lower() for value in fallback_routes if clean(value))
    if not official_kinds:
        raise ValueError(f"{channel_id} must declare official full-text candidate kinds")
    if any(name not in identifier_names for name in required_official_names):
        raise ValueError(
            f"{channel_id} requires an undeclared official full-text identifier"
        )
    fallback_kinds = fallback_candidate_kinds(channel_id, routes)

    def validate(
        paper: dict[str, Any],
        text: str,
        attempt: dict[str, Any],
        baseline_ok: bool,
    ) -> tuple[bool, dict[str, Any]]:
        urls = [
            unquote(clean(attempt.get(name))).lower()
            for name in ("requested_url", "url")
            if clean(attempt.get(name))
        ]
        hosts_seen = [urlparse(url).netloc.lower() for url in urls]
        kind = clean(attempt.get("kind")).lower()
        expected = {name: identifier(paper, name) for name in identifier_names if identifier(paper, name)}
        route_blob = " ".join(
            clean(value).lower()
            for key, value in attempt.items()
            if key in {"url", "requested_url", *identifier_names}
            and not isinstance(value, (dict, list))
        )
        normalized_evidence = re.sub(
            r"\s+",
            "",
            unquote(f"{route_blob} {clean(text).lower()}"),
        )
        evidence = {}
        for name, value in expected.items():
            compact = re.sub(r"\s+", "", value)
            evidence[name] = bool(compact and compact in normalized_evidence)
        official_host_route = any(
            host == item or host.endswith("." + item)
            for host in hosts_seen
            for item in hosts
        )
        official_pattern_match = not url_patterns or any(
            re.search(pattern, url, re.IGNORECASE)
            for pattern in url_patterns
            for url in urls
        )
        official_kind_match = kind in official_kinds
        required_official_identifier_match = all(
            evidence.get(name) is True for name in required_official_names
        )
        official_route = (
            official_host_route
            and official_pattern_match
            and official_kind_match
            and required_official_identifier_match
        )
        fallback_evidence_ok, fallback_evidence = _fallback_evidence_ok(paper, attempt)
        verified_fallback_route = kind in fallback_kinds and fallback_evidence_ok
        identifier_match = bool(evidence) and (
            all(evidence.values()) if require_all_identifiers else any(evidence.values())
        )
        retitled_arxiv_fallback = bool(
            kind == "arxiv_exact_title_pdf"
            and fallback_evidence.get("retitled_identity") is True
        )
        accepted = bool(
            (baseline_ok or retitled_arxiv_fallback)
            and (official_route or verified_fallback_route)
        )
        return accepted, {
            "channel": channel_id,
            "baseline_title_author_ok": bool(baseline_ok),
            "official_route": official_route,
            "official_host_route": official_host_route,
            "official_url_pattern_match": official_pattern_match,
            "official_candidate_kind_match": official_kind_match,
            "allowed_official_candidate_kinds": list(official_kinds),
            "required_official_identifiers": list(required_official_names),
            "required_official_identifier_match": required_official_identifier_match,
            "identifier_evidence": evidence,
            "identifier_match": identifier_match,
            "verified_fallback_route": verified_fallback_route,
            "retitled_arxiv_fallback": retitled_arxiv_fallback,
            "fallback_identity_evidence": fallback_evidence,
            "fallback_kind": kind,
            "allowed_fallback_routes": list(routes),
            "require_all_identifiers": require_all_identifiers,
            "accepted": accepted,
        }

    return validate
