from __future__ import annotations

import re
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from .base import (
    Channel,
    FullTextCachePolicy,
    FullTextPolicy,
    MetadataCachePathBuilder,
    MetadataPolicy,
    annual_metadata_cache_path,
)
from .conference_common import conference_cache_validator
from .fulltext_common import (
    channel_aliases,
    channel_cache_matcher,
    channel_identity,
    conference_html_policy,
    fallback_candidate_kinds,
    owner_matcher,
)


def conference_channel(
    *,
    channel_id: str,
    official_source: str,
    metadata_fetcher: Callable,
    metadata_schema: int,
    metadata_workers: int,
    pdf_workers: int,
    required_metadata_fields: tuple[str, ...],
    pdf_builder: Callable,
    fulltext_identity_validator: Callable,
    official_fulltext_candidate_kinds: Iterable[str],
    fulltext_fallback_routes: Iterable[str],
    primary_identifiers: Iterable[str],
    official_fulltext_hosts: Iterable[str],
    official_fulltext_url_patterns: Iterable[str] = (),
    fulltext_schema: int,
    owner_hosts: Iterable[str] = (),
    owner_path_markers: Iterable[str] = (),
    venue_tokens: Iterable[str] = (),
    accepted_adapters: Iterable[str] = (),
    completion_evidence_kinds: Iterable[str] = (),
    metadata_cache_extra_validator: Callable | None = None,
    metadata_cache_path: MetadataCachePathBuilder | None = None,
    edition_year_parity: int | None = None,
    year_lookback: int = 3,
    allow_pmc_xml: bool = False,
    fulltext_resolver: Callable | None = None,
) -> Channel:
    identifiers = tuple(primary_identifiers)
    official_hosts = tuple(str(value).lower() for value in official_fulltext_hosts)
    official_patterns = tuple(str(value) for value in official_fulltext_url_patterns)
    official_kinds = tuple(
        str(value).lower() for value in official_fulltext_candidate_kinds
    )
    fallback_routes = tuple(str(value).lower() for value in fulltext_fallback_routes)
    if not official_kinds or any(
        not value.startswith(f"{channel_id}_") for value in official_kinds
    ):
        raise ValueError(
            f"{channel_id} official full-text candidate kinds must be channel-namespaced"
        )
    fallback_candidate_kinds(channel_id, fallback_routes)

    def cache_identity(paper: dict[str, Any]) -> dict[str, str]:
        return channel_identity(channel_id, paper, primary_identifiers=identifiers)

    def cache_aliases(paper: dict[str, Any]) -> list[str]:
        return channel_aliases(channel_id, paper, primary_identifiers=identifiers)

    def normalized_candidates(builder: Callable, paper: dict[str, Any]) -> list[dict[str, Any]]:
        candidates = []
        for candidate in builder(paper):
            row = dict(candidate)
            candidate_url = str(row.get("url") or "")
            host = urlparse(candidate_url).netloc.lower()
            official_host = any(
                host == value or host.endswith("." + value)
                for value in official_hosts
            )
            official_pattern = (
                not official_patterns
                or any(re.search(pattern, candidate_url, re.IGNORECASE) for pattern in official_patterns)
            )
            official = official_host and official_pattern
            if not official:
                if official_host and not official_pattern:
                    continue
                if "metadata_pdf" not in fallback_routes:
                    continue
                row["kind"] = f"{channel_id}_metadata_pdf"
                row.pop("official_source", None)
                row["identity_evidence"] = {"type": "metadata_locator"}
            elif str(row.get("kind") or "").lower() not in official_kinds:
                raise ValueError(
                    f"{channel_id} PDF builder returned an undeclared official candidate kind"
                )
            candidates.append(row)
        return candidates

    def channel_candidates(paper: dict[str, Any]) -> list[dict[str, Any]]:
        return normalized_candidates(pdf_builder, paper)

    cache_validator = conference_cache_validator(
        channel_id,
        schema=metadata_schema,
        required_fields=required_metadata_fields,
        accepted_adapters=accepted_adapters,
        completion_evidence_kinds=completion_evidence_kinds,
    )
    if metadata_cache_extra_validator is not None:
        base_validator = cache_validator

        def cache_validator(payload: dict[str, Any], source: dict[str, Any]):
            valid, audit = base_validator(payload, source)
            extra_valid, extra_audit = metadata_cache_extra_validator(payload, source)
            audit["channel_specific_audit"] = extra_audit
            return valid and extra_valid, audit

    return Channel(
        id=channel_id,
        kind="conference",
        official_source=official_source,
        paper_matcher=owner_matcher(
            channel_id,
            hosts=owner_hosts,
            path_markers=owner_path_markers,
            venue_tokens=venue_tokens,
        ),
        metadata=MetadataPolicy(
            fetcher=metadata_fetcher,
            schema=metadata_schema,
            workers=metadata_workers,
            cache_validator=cache_validator,
            cache_path=metadata_cache_path or annual_metadata_cache_path(channel_id),
            required_fields=required_metadata_fields,
            edition_year_parity=edition_year_parity,
            year_lookback=year_lookback,
        ),
        fulltext=FullTextPolicy(
            workers=pdf_workers,
            candidates=channel_candidates,
            identity_validator=fulltext_identity_validator,
            html_policy=conference_html_policy,
            official_candidate_kinds=official_kinds,
            fallback_routes=fallback_routes,
            allow_pmc_xml=allow_pmc_xml,
            resolve_paper=fulltext_resolver,
        ),
        fulltext_cache=FullTextCachePolicy(
            schema=fulltext_schema,
            identity_builder=cache_identity,
            alias_builder=cache_aliases,
            matcher=channel_cache_matcher(
                channel_id,
                primary_identifiers=identifiers,
            ),
        ),
    )
