from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..storage import METADATA_CACHE_ROOT
from .runtime import AuthoritativeEmptyCatalog, assert_required_metadata

MetadataFetcher = Callable[[dict[str, Any]], tuple[list[dict[str, Any]], dict[str, Any]]]
CONFERENCE_METADATA_FIELDS = (
    "title", "abstract", "authors", "published", "year", "venue", "url|pdf_url",
)


@dataclass(frozen=True)
class Channel:
    """Complete channel contract.

    A channel owns source selection, retry/concurrency labels, cache namespace,
    cache acceptance and official PDF derivation.  Shared code may execute HTTP,
    validate identities and publish files, but may not change these decisions.
    """

    id: str
    kind: str
    metadata_fetcher: MetadataFetcher
    metadata_schema: int
    metadata_workers: int
    pdf_workers: int
    official_source: str
    cache_validator: Callable[[dict[str, Any], dict[str, Any]], tuple[bool, dict[str, Any]]]
    pdf_builder: Callable[[dict[str, Any]], list[dict[str, str]]]
    required_metadata_fields: tuple[str, ...]
    edition_year_parity: int | None = None
    year_lookback: int = 3

    def metadata_cache_path(self, spec: dict[str, Any]) -> Path:
        if self.kind == "conference":
            years = spec.get("years") or []
            year = str(years[0]) if len(years) == 1 else "-".join(str(v) for v in years)
            return METADATA_CACHE_ROOT / self.id / f"{year}.json"
        raise ValueError(f"{self.id} uses partitioned cache paths")

    def validate_cache(
        self, payload: dict[str, Any], spec: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        if payload.get("channel") not in (None, self.id):
            return False, {"reason": "channel_mismatch"}
        try:
            if int(payload.get("schema_version") or 0) != self.metadata_schema:
                return False, {"reason": "schema_version_mismatch"}
            return self.cache_validator(payload, spec)
        except (KeyError, TypeError, ValueError) as exc:
            return False, {
                "reason": "cache_contract_error",
                "error_type": type(exc).__name__,
            }

    def fetch_metadata(
        self,
        spec: dict[str, Any],
        *,
        fetch_exact: MetadataFetcher | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        years = [int(value) for value in spec.get("years") or []]
        if self.kind != "conference":
            runtime_spec = {**spec, "_channel_metadata_workers": self.metadata_workers}
            rows, receipt = (fetch_exact or self.metadata_fetcher)(runtime_spec)
            assert_required_metadata(self.id, rows, self.required_metadata_fields)
            return rows, dict(receipt)
        if len(years) != 1:
            raise ValueError(f"{self.id} requires exactly one requested year")

        requested_year = years[0]
        attempts: list[dict[str, Any]] = []
        authoritative_empty: AuthoritativeEmptyCatalog | None = None
        exact = fetch_exact or self.metadata_fetcher
        for year in range(requested_year, requested_year - self.year_lookback - 1, -1):
            if self.edition_year_parity is not None and year % 2 != self.edition_year_parity:
                attempts.append({"year": year, "status": "not_scheduled"})
                continue
            runtime_spec = {
                **spec,
                "years": [year],
                "_channel_metadata_workers": self.metadata_workers,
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
            audit = assert_required_metadata(self.id, rows, self.required_metadata_fields)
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
                "channel_metadata_workers": self.metadata_workers,
                "required_metadata_audit": audit,
            })
            return rows, receipt

        message = (
            f"{self.id} has no authoritative complete catalog in candidate years "
            f"{[item['year'] for item in attempts]}"
        )
        raise AuthoritativeEmptyCatalog(message) from authoritative_empty

    def pdf_candidates(self, paper: dict[str, Any]) -> list[dict[str, str]]:
        return self.pdf_builder(paper)
