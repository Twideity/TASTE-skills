from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..storage import METADATA_CACHE_ROOT
from .runtime import AuthoritativeEmptyCatalog, assert_required_metadata

MetadataFetcher = Callable[[dict[str, Any]], tuple[list[dict[str, Any]], dict[str, Any]]]
MetadataCacheValidator = Callable[[dict[str, Any], dict[str, Any]], tuple[bool, dict[str, Any]]]
MetadataCachePathBuilder = Callable[[dict[str, Any]], Path]
MetadataPartitionPathBuilder = Callable[..., Path]
LegacyMetadataRowUpgrader = Callable[[dict[str, Any]], dict[str, Any]]
PaperMatcher = Callable[[dict[str, Any]], bool]
FullTextCandidateBuilder = Callable[[dict[str, Any]], list[dict[str, Any]]]
FullTextIdentityValidator = Callable[
    [dict[str, Any], str, dict[str, Any], bool],
    tuple[bool, dict[str, Any]],
]
FullTextHtmlPolicy = Callable[[dict[str, Any], str], tuple[bool, str]]
FullTextIdentityBuilder = Callable[[dict[str, Any]], dict[str, str]]
FullTextAliasBuilder = Callable[[dict[str, Any]], list[str]]
FullTextCacheMatcher = Callable[[dict[str, Any], dict[str, Any]], bool]

CONFERENCE_METADATA_FIELDS = (
    "title", "abstract", "authors", "year", "venue", "url|pdf_url",
    "track", "metadata.track", "metadata.track_source",
)
PRESENTATION_METADATA_FIELDS = CONFERENCE_METADATA_FIELDS + (
    "presentation_type", "metadata.presentation_type", "metadata.presentation_source",
)


def annual_metadata_cache_path(channel_id: str) -> MetadataCachePathBuilder:
    def build(spec: dict[str, Any]) -> Path:
        years = spec.get("years") or []
        year = str(years[0]) if len(years) == 1 else "-".join(str(value) for value in years)
        return METADATA_CACHE_ROOT / channel_id / f"{year}.json"

    return build


@dataclass(frozen=True)
class MetadataPolicy:
    fetcher: MetadataFetcher
    schema: int
    workers: int
    cache_validator: MetadataCacheValidator
    cache_path: MetadataCachePathBuilder | None
    required_fields: tuple[str, ...]
    legacy_row_upgrader: LegacyMetadataRowUpgrader
    legacy_schemas: tuple[int, ...] = ()
    edition_year_parity: int | None = None
    year_lookback: int = 3
    partition_cache_path: MetadataPartitionPathBuilder | None = None
    stage_path: MetadataPartitionPathBuilder | None = None


@dataclass(frozen=True)
class FullTextPolicy:
    workers: int
    candidates: FullTextCandidateBuilder
    identity_validator: FullTextIdentityValidator
    html_policy: FullTextHtmlPolicy
    official_candidate_kinds: tuple[str, ...]
    fallback_routes: tuple[str, ...]
    allow_pmc_xml: bool
    cached_candidates: FullTextCandidateBuilder | None = None


@dataclass(frozen=True)
class FullTextCachePolicy:
    schema: int
    legacy_schemas: tuple[int, ...]
    identity_builder: FullTextIdentityBuilder
    alias_builder: FullTextAliasBuilder
    matcher: FullTextCacheMatcher


@dataclass(frozen=True)
class Channel:
    """One channel's complete acquisition ownership boundary.

    Channel-specific metadata, full-text and cache decisions live in the owning
    adapter. Shared code may execute HTTP, validate generic body structure and
    publish files, but it must not branch on channel names.
    """

    id: str
    kind: str
    official_source: str
    paper_matcher: PaperMatcher
    metadata: MetadataPolicy
    fulltext: FullTextPolicy
    fulltext_cache: FullTextCachePolicy

    @property
    def metadata_schema(self) -> int:
        return self.metadata.schema

    @property
    def metadata_workers(self) -> int:
        return self.metadata.workers

    @property
    def pdf_workers(self) -> int:
        return self.fulltext.workers

    @property
    def required_metadata_fields(self) -> tuple[str, ...]:
        return self.metadata.required_fields

    @property
    def legacy_metadata_schemas(self) -> tuple[int, ...]:
        return self.metadata.legacy_schemas

    @property
    def fulltext_schema(self) -> int:
        return self.fulltext_cache.schema

    @property
    def legacy_fulltext_schemas(self) -> tuple[int, ...]:
        return self.fulltext_cache.legacy_schemas

    def metadata_cache_path(self, spec: dict[str, Any]) -> Path:
        if self.metadata.cache_path is None:
            raise ValueError(f"{self.id} uses channel-owned partitioned metadata cache paths")
        return self.metadata.cache_path(spec)

    def metadata_partition_cache_path(self, *parts: Any) -> Path:
        if self.metadata.partition_cache_path is None:
            raise ValueError(f"{self.id} does not use partitioned metadata cache paths")
        return self.metadata.partition_cache_path(*parts)

    def metadata_stage_path(self, *parts: Any) -> Path:
        if self.metadata.stage_path is None:
            raise ValueError(f"{self.id} does not use channel-owned metadata staging paths")
        return self.metadata.stage_path(*parts)

    def validate_cache(
        self, payload: dict[str, Any], spec: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        if payload.get("channel") not in (None, self.id):
            return False, {"reason": "channel_mismatch"}
        try:
            if int(payload.get("schema_version") or 0) != self.metadata.schema:
                return False, {"reason": "schema_version_mismatch"}
            return self.metadata.cache_validator(payload, spec)
        except (KeyError, TypeError, ValueError) as exc:
            return False, {
                "reason": "cache_contract_error",
                "error_type": type(exc).__name__,
            }

    def upgrade_legacy_metadata_row(self, row: dict[str, Any]) -> dict[str, Any]:
        upgraded = self.metadata.legacy_row_upgrader(dict(row))
        if not isinstance(upgraded, dict):
            raise ValueError(f"{self.id} legacy metadata upgrader returned a non-object")
        return upgraded

    def fetch_metadata(
        self,
        spec: dict[str, Any],
        *,
        fetch_exact: MetadataFetcher | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        years = [int(value) for value in spec.get("years") or []]
        if self.kind != "conference":
            runtime_spec = {
                **spec,
                "_channel_metadata_workers": self.metadata.workers,
                "_channel_required_metadata_fields": self.metadata.required_fields,
            }
            rows, receipt = (fetch_exact or self.metadata.fetcher)(runtime_spec)
            if rows:
                assert_required_metadata(self.id, rows, self.metadata.required_fields)
            return rows, dict(receipt)
        if len(years) != 1:
            raise ValueError(f"{self.id} requires exactly one requested year")

        requested_year = years[0]
        attempts: list[dict[str, Any]] = []
        authoritative_empty: AuthoritativeEmptyCatalog | None = None
        exact = fetch_exact or self.metadata.fetcher
        for year in range(
            requested_year,
            requested_year - self.metadata.year_lookback - 1,
            -1,
        ):
            if (
                self.metadata.edition_year_parity is not None
                and year % 2 != self.metadata.edition_year_parity
            ):
                attempts.append({"year": year, "status": "not_scheduled"})
                continue
            runtime_spec = {
                **spec,
                "years": [year],
                "_channel_metadata_workers": self.metadata.workers,
                "_channel_required_metadata_fields": self.metadata.required_fields,
            }
            try:
                rows, receipt = exact(runtime_spec)
            except AuthoritativeEmptyCatalog as exc:
                authoritative_empty = exc
                attempts.append({
                    "year": year,
                    "status": "authoritative_empty",
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:500],
                })
                continue
            audit = assert_required_metadata(self.id, rows, self.metadata.required_fields)
            receipt = dict(receipt)
            attempts.append({
                "year": year,
                "status": "complete",
                "count": len(rows),
                "adapter": receipt.get("adapter"),
            })
            receipt.update({
                "requested_years": [requested_year],
                "effective_years": [year],
                "year_fallback": year != requested_year,
                "year_fallback_reason": (
                    "newer regular editions were authoritatively absent"
                    if year != requested_year else ""
                ),
                "year_attempts": attempts,
                "channel": self.id,
                "channel_metadata_workers": self.metadata.workers,
                "required_metadata_audit": audit,
                "track_counts": dict(sorted(Counter(
                    str(row.get("track") or "") for row in rows
                ).items())),
                "presentation_type_counts": dict(sorted(Counter(
                    str(row.get("presentation_type") or "") for row in rows
                    if row.get("presentation_type")
                ).items())),
            })
            return rows, receipt

        message = (
            f"{self.id} has no authoritative complete catalog in candidate years "
            f"{[item['year'] for item in attempts]}"
        )
        raise AuthoritativeEmptyCatalog(message) from authoritative_empty

    def owns_paper(self, paper: dict[str, Any]) -> bool:
        return bool(self.paper_matcher(paper))

    def pdf_candidates(self, paper: dict[str, Any]) -> list[dict[str, Any]]:
        return self.fulltext.candidates(paper)

    def cached_pdf_candidates(self, paper: dict[str, Any]) -> list[dict[str, Any]]:
        builder = self.fulltext.cached_candidates or self.fulltext.candidates
        return builder(paper)

    def allows_fulltext_fallback(self, route: str) -> bool:
        return route in self.fulltext.fallback_routes

    def validate_fulltext_identity(
        self,
        paper: dict[str, Any],
        text: str,
        attempt: dict[str, Any],
        baseline_ok: bool,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            return self.fulltext.identity_validator(paper, text, attempt, baseline_ok)
        except (KeyError, TypeError, ValueError) as exc:
            return False, {
                "channel": self.id,
                "reason": "channel_identity_validator_error",
                "error_type": type(exc).__name__,
            }

    def html_route_allowed(self, paper: dict[str, Any], url: str) -> tuple[bool, str]:
        return self.fulltext.html_policy(paper, url)

    def fulltext_identity(self, paper: dict[str, Any]) -> dict[str, str]:
        identity = self.fulltext_cache.identity_builder(paper)
        if not isinstance(identity, dict) or not identity:
            raise ValueError(f"{self.id} did not produce a full-text cache identity")
        return {str(key): str(value) for key, value in identity.items() if str(value)}

    def fulltext_aliases(self, paper: dict[str, Any]) -> list[str]:
        aliases = self.fulltext_cache.alias_builder(paper)
        prefix = f"channel:{self.id}|"
        if not aliases or any(not str(alias).startswith(prefix) for alias in aliases):
            raise ValueError(f"{self.id} produced an invalid full-text cache alias")
        return list(dict.fromkeys(str(alias) for alias in aliases))

    def fulltext_cache_matches(
        self,
        paper: dict[str, Any],
        cached_paper: dict[str, Any],
    ) -> bool:
        try:
            return bool(self.fulltext_cache.matcher(paper, cached_paper))
        except (KeyError, TypeError, ValueError):
            return False
