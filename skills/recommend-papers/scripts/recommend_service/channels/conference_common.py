from __future__ import annotations

import re
from typing import Any, Iterable

from ..storage import stable_hash
from .identifiers import canonical
from .runtime import abstract_is_available_or_verified, clean, required_metadata_audit, conference_required_fields


def _date_text(value: Any) -> str:
    text = clean(value)[:10]
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else ""


def _paper_identity(row: dict[str, Any]) -> str:
    identifiers = row.get("identifiers") if isinstance(row.get("identifiers"), dict) else {}
    for key in ("doi", "arxiv_id", "openreview_id", "pmcid", "acl_anthology_id", "ijcai_paper_id"):
        value = clean(identifiers.get(key) or row.get(key))
        if key in {"doi", "pmcid"}:
            value = value.lower()
        if value:
            return f"{key}:{value}"
    title = re.sub(r"[^a-z0-9]+", "", clean(row.get("title")).lower())
    authors = row.get("authors") if isinstance(row.get("authors"), list) else []
    first_author = re.sub(r"[^a-z0-9]+", "", clean(authors[0] if authors else "").lower())
    year = clean(row.get("year") or _date_text(row.get("published"))[:4])
    return f"title:{title}|author:{first_author}|year:{year}"


def _metadata_audit(
    rows: list[dict[str, Any]],
    *,
    required_fields: tuple[str, ...],
    require_official_categories: bool,
) -> dict[str, Any]:
    count = len(rows)
    malformed = sum(not isinstance(row, dict) for row in rows)
    identities = [
        _paper_identity(row) if isinstance(row, dict) else f"malformed:{index}"
        for index, row in enumerate(rows)
    ]
    unique = len(set(identities))
    invalid_abstracts = [
        clean(row.get("title")) if isinstance(row, dict) else "<malformed-row>"
        for row in rows
        if not abstract_is_available_or_verified(row)
    ]
    categorized = sum(isinstance(row, dict) and bool(row.get("categories")) for row in rows)
    required = required_metadata_audit(rows, required_fields)
    complete = bool(unique == count and required["required_metadata_complete"])
    if require_official_categories:
        complete = complete and categorized == count
    return {
        "record_count": count,
        "unique_identity_count": unique,
        "duplicate_count": count - unique,
        "malformed_record_count": malformed,
        "invalid_abstract_count": len(invalid_abstracts),
        "invalid_abstract_examples": invalid_abstracts[:5],
        "category_coverage": round(categorized / count, 6) if count else 0.0,
        "full_abstract_required": "abstract" in required_fields,
        "official_categories_expected": require_official_categories,
        "metadata_completeness_ok": complete,
        **required,
    }


def conference_cache_validator(
    channel_id: str,
    *,
    schema: int,
    required_fields: tuple[str, ...],
    accepted_adapters: Iterable[str] = (),
    completion_evidence_kinds: Iterable[str] = (),
):
    adapter_allowlist = {clean(value) for value in accepted_adapters if clean(value)}
    evidence_allowlist = {clean(value) for value in completion_evidence_kinds if clean(value)}

    def validate(payload: dict[str, Any], source: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if not isinstance(payload, dict):
            return False, {"reason": "payload_not_object"}
        receipt = payload.get("receipt") if isinstance(payload.get("receipt"), dict) else {}
        rows = payload.get("papers") if isinstance(payload.get("papers"), list) else []
        payload_source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        try:
            requested_years = [int(value) for value in source.get("years") or []]
            payload_years = [int(value) for value in payload_source.get("years") or []]
            payload_schema = int(payload.get("schema_version") or 0)
        except (TypeError, ValueError):
            return False, {"reason": "invalid_year_or_schema_binding"}
        expected_year = requested_years[0] if len(requested_years) == 1 else 0
        row_years = []
        row_venues = []
        for row in rows:
            if not isinstance(row, dict):
                row_years.append(0)
                row_venues.append("")
                continue
            try:
                row_years.append(int(row.get("year") or _date_text(row.get("published"))[:4] or 0))
            except (TypeError, ValueError):
                row_years.append(0)
            row_venues.append(canonical(row.get("venue")))
        source_binding_ok = (
            clean(payload_source.get("type")).lower() == "venue"
            and canonical(payload_source.get("venue_id") or payload_source.get("venue")) == channel_id
            and payload_years == requested_years
        )
        cache_key_ok = bool(payload_source) and clean(payload.get("cache_key")) == stable_hash(payload_source)
        payload_binding_ok = clean(payload.get("channel")) == channel_id and payload_schema == schema
        row_binding_ok = bool(
            rows
            and all(year == expected_year for year in row_years)
            and all(value == channel_id for value in row_venues)
            and all(isinstance(row, dict) and clean(row.get("source_type")).lower() == "venue" for row in rows)
        )
        try:
            receipt_requested = [int(value) for value in receipt.get("requested_years") or []]
            receipt_effective = [int(value) for value in receipt.get("effective_years") or []]
        except (TypeError, ValueError):
            receipt_requested, receipt_effective = [], []
        receipt_binding_ok = (
            receipt.get("count") == len(rows)
            and receipt.get("discovered_count") == len(rows)
            and receipt_effective == requested_years
            and len(receipt_requested) == 1
            and receipt_requested[0] >= expected_year
            and canonical(receipt.get("channel")) == channel_id
        )
        audit = _metadata_audit(
            rows,
            required_fields=conference_required_fields(
                required_fields, allow_metadata_gaps=source.get("allow_metadata_gaps") is True
            ),
            require_official_categories=source.get("require_official_categories") is True,
        )
        adapter_ok = not adapter_allowlist or clean(receipt.get("adapter")) in adapter_allowlist
        completion_evidence = receipt.get("catalog_completion_evidence") if isinstance(receipt.get("catalog_completion_evidence"), dict) else {}
        evidence_ok = not evidence_allowlist
        if evidence_allowlist:
            try:
                evidence_ok = (
                    clean(completion_evidence.get("kind")) in evidence_allowlist
                    and canonical(completion_evidence.get("channel")) == channel_id
                    and int(completion_evidence.get("year") or 0) == expected_year
                    and int(completion_evidence.get("observed_count") or 0) == len(rows)
                    and int(completion_evidence.get("source_candidate_count") or 0) == len(rows)
                )
            except (TypeError, ValueError):
                evidence_ok = False
        audit.update({
            "declared_metadata_audit": required_metadata_audit(rows, required_fields),
            "requested_year": expected_year,
            "wrong_year_count": sum(year != expected_year for year in row_years),
            "wrong_venue_count": sum(value != channel_id for value in row_venues),
            "source_binding_ok": source_binding_ok,
            "cache_key_ok": cache_key_ok,
            "payload_binding_ok": payload_binding_ok,
            "row_binding_ok": row_binding_ok,
            "receipt_binding_ok": receipt_binding_ok,
            "receipt_requested_years": receipt_requested,
            "receipt_effective_years": receipt_effective,
            "adapter_ok": adapter_ok,
            "catalog_completion_evidence": completion_evidence or None,
            "catalog_completion_evidence_ok": evidence_ok,
            "exhausted": receipt.get("exhausted"),
            "truncated": receipt.get("truncated"),
        })
        complete = (
            receipt.get("status") == "complete"
            and receipt.get("complete_catalog") is True
            and receipt.get("exhausted") is True
            and receipt.get("truncated") is False
            and bool(receipt.get("exhaustion_proof"))
            and source_binding_ok
            and cache_key_ok
            and payload_binding_ok
            and row_binding_ok
            and receipt_binding_ok
            and adapter_ok
            and evidence_ok
            and audit["metadata_completeness_ok"]
        )
        return complete, audit

    return validate
