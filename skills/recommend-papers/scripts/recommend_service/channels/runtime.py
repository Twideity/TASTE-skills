from __future__ import annotations

import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from ..http import get, concurrency_limit, service_for
from ..storage import DATA_ROOT, read_json, write_json


_ABSTRACT_UI_CONTROL_RE = re.compile(
    r"(?:\s*(?:show\s+(?:more|less)|read\s+(?:more|less)|"
    r"\u663e\u793a\u66f4\u591a|\u663e\u793a\u8f83\u5c11|\u5c55\u5f00|\u6536\u8d77)\s*[\u3002. ]?\s*)+$",
    re.IGNORECASE,
)
_ABSTRACT_PLACEHOLDER_RE = re.compile(
    r"^(?:abstract\s*)?(?:not\s+available|unavailable|none|n/?a|tbd|"
    r"to\s+be\s+(?:added|announced|determined)|coming\s+soon)\.?$",
    re.IGNORECASE,
)


class AuthoritativeEmptyCatalog(RuntimeError):
    """The official production route was exhausted and exposed no records."""


class IncompleteCatalogError(RuntimeError):
    """The official route returned a corpus that cannot be published safely."""


def clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def set_track(row: dict[str, Any], track: Any, *, source: str) -> str:
    """Bind one official scientific/program track to both public metadata views."""
    label = clean(track)
    metadata = row.setdefault("metadata", {})
    row["track"] = label
    metadata["track"] = label
    metadata["track_source"] = clean(source)
    return label


def set_presentation_type(row: dict[str, Any], value: Any, *, source: str) -> str:
    """Bind an official oral/spotlight/poster label without overloading track."""
    label = clean(value).lower()
    metadata = row.setdefault("metadata", {})
    row["presentation_type"] = label
    metadata["presentation_type"] = label
    metadata["presentation_source"] = clean(source)
    return label


def clean_abstract(value: Any) -> str:
    return _ABSTRACT_UI_CONTROL_RE.sub("", clean(value)).strip()


def abstract_is_real(value: Any) -> bool:
    text = clean_abstract(value)
    lexical_words = len(re.findall(r"\b[\w'-]+\b", text, re.UNICODE))
    cjk_chars = len(re.findall(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))
    if len(text) < 50 or (lexical_words < 8 and cjk_chars < 30):
        return False
    lower = text.lower()
    if _ABSTRACT_PLACEHOLDER_RE.fullmatch(text):
        return False
    if lower.startswith("correct abstract if needed. retain xml formatting tags"):
        return False
    if re.search(r"\.\s+(?:proceedings|findings)\s+of\s+the\b.*\b(?:19|20)\d{2}\.?$", text, re.I):
        return False
    return True


def abstract_unavailable_verified(row: Any) -> bool:
    """Accept an absent abstract only with structured official-source proof."""
    if not isinstance(row, dict):
        return False
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    evidence = metadata.get("abstract_unavailable_evidence")
    return bool(
        metadata.get("abstract_unavailable_verified") is True
        and isinstance(evidence, dict)
        and clean(evidence.get("source"))
        and evidence.get("identity_verified") is True
        and evidence.get("official_source_checked") is True
    )


def official_short_abstract_verified(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    evidence=(row.get("metadata") or {}).get("official_short_abstract")
    text=clean_abstract(row.get("abstract"))
    return bool(isinstance(evidence, dict) and text and not _ABSTRACT_PLACEHOLDER_RE.fullmatch(text)
                and evidence.get("source")=="arxiv_atom_summary"
                and clean(evidence.get("value"))==text
                and evidence.get("source_url")==row.get("url")
                and str(row.get("url","")).startswith("https://arxiv.org/abs/")
                and evidence.get("versioned_id")==((row.get("identifiers") or {}).get("arxiv_versioned_id"))
                and evidence.get("versioned_id"))


def abstract_is_available_or_verified(row: Any) -> bool:
    return bool(
        isinstance(row, dict)
        and (
            abstract_is_real(row.get("abstract"))
            or abstract_unavailable_verified(row)
            or official_short_abstract_verified(row)
        )
    )


def metadata_field_present(row: dict[str, Any], field: str) -> bool:
    """Validate one declared channel field without percentage heuristics."""
    alternatives = [part.strip() for part in field.split("|") if part.strip()]
    for alternative in alternatives:
        value: Any = row
        for part in alternative.split("."):
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if alternative == "abstract":
            present = abstract_is_available_or_verified(row)
        elif alternative == "authors":
            present = isinstance(value, list) and bool([item for item in value if clean(item)])
        elif isinstance(value, (list, dict)):
            present = bool(value)
        else:
            present = bool(clean(value))
        if present:
            return True
    return False


def required_metadata_audit(
    rows: list[dict[str, Any]],
    required_fields: tuple[str, ...],
) -> dict[str, Any]:
    missing_counts = {field: 0 for field in required_fields}
    examples: dict[str, list[str]] = {field: [] for field in required_fields}
    malformed = 0
    track_mismatches: list[str] = []
    presentation_mismatches: list[str] = []
    invalid_presentations: list[str] = []
    require_track = "track" in required_fields
    require_presentation = "presentation_type" in required_fields
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            malformed += 1
            for field in required_fields:
                missing_counts[field] += 1
                if len(examples[field]) < 5:
                    examples[field].append(f"<malformed-row-{index}>")
            continue
        label = clean(row.get("title")) or f"<row-{index}>"
        for field in required_fields:
            if metadata_field_present(row, field):
                continue
            missing_counts[field] += 1
            if len(examples[field]) < 5:
                examples[field].append(label)
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if require_track:
            public_track = clean(row.get("track"))
            nested_track = clean(metadata.get("track"))
            if public_track != nested_track and len(track_mismatches) < 5:
                track_mismatches.append(label)
        if require_presentation:
            public_presentation = clean(row.get("presentation_type")).lower()
            nested_presentation = clean(metadata.get("presentation_type")).lower()
            if public_presentation != nested_presentation and len(presentation_mismatches) < 5:
                presentation_mismatches.append(label)
            if public_presentation not in {"oral", "spotlight", "poster"} and len(invalid_presentations) < 5:
                invalid_presentations.append(label)
    return {
        "required_fields": list(required_fields),
        "missing_required_field_counts": missing_counts,
        "missing_required_field_examples": examples,
        "malformed_record_count": malformed,
        "track_mismatch_examples": track_mismatches,
        "presentation_mismatch_examples": presentation_mismatches,
        "invalid_presentation_examples": invalid_presentations,
        "required_metadata_complete": bool(rows) and not malformed
        and not any(missing_counts.values())
        and not track_mismatches
        and not presentation_mismatches
        and not invalid_presentations,
    }


def assert_required_metadata(
    channel_id: str,
    rows: list[dict[str, Any]],
    required_fields: tuple[str, ...],
) -> dict[str, Any]:
    audit = required_metadata_audit(rows, required_fields)
    if not audit["required_metadata_complete"]:
        raise IncompleteCatalogError(
            f"{channel_id} required metadata is incomplete: "
            f"missing={audit['missing_required_field_counts']}, "
            f"examples={audit['missing_required_field_examples']}"
        )
    return audit


def conference_required_fields(
    required_fields: tuple[str, ...], *, allow_metadata_gaps: bool = False,
) -> tuple[str, ...]:
    """Keep catalog identity mandatory while exposing optional evidence gaps.

    This does not relax a channel's pagination/count or full-text identity checks.
    A catalog may identify a paper whose abstract or presentation is unavailable.
    """
    if not allow_metadata_gaps:
        return required_fields
    optional = {
        "abstract", "authors", "track", "metadata.track", "metadata.track_source",
        "presentation_type", "metadata.presentation_type", "metadata.presentation_source",
    }
    return tuple(field for field in required_fields if field not in optional)


def response(url: str, *, timeout: int = 60):
    result = get(url, timeout=timeout)
    result.raise_for_status()
    return result


def catalog_response(
    url: str,
    *,
    label: str,
    year: int,
    timeout: int = 60,
    not_found_is_authoritative: bool = False,
):
    result = get(url, timeout=timeout)
    if result.status_code == 404:
        error = AuthoritativeEmptyCatalog if not_found_is_authoritative else IncompleteCatalogError
        raise error(f"{label} has no published catalog for {year}")
    result.raise_for_status()
    return result


def looks_like_title(value: Any) -> bool:
    text = clean(value)
    return len(text) >= 8 and len(text.split()) >= 2 and text.lower() not in {
        "view paper", "view details", "paper details", "download pdf", "abstract", "title tbd",
    }


def worker_count(spec: dict[str, Any], fallback: int = 1) -> int:
    try:
        return max(1, int(spec.get("_channel_metadata_workers") or fallback))
    except (TypeError, ValueError):
        return max(1, fallback)


def _detail_stage_dir(spec: dict[str, Any], adapter: str) -> Path:
    channel = re.sub(
        r"[^a-z0-9._-]+",
        "_",
        clean(spec.get("venue_id") or spec.get("venue") or "venue").lower(),
    )
    year = str(int((spec.get("years") or [0])[0]))
    adapter_key = re.sub(r"[^a-z0-9._-]+", "_", clean(adapter).lower())
    return DATA_ROOT / "state" / "venue-staging" / channel / year / adapter_key


def checkpointed_details(
    spec: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    adapter: str,
    enrich,
    workers: int,
) -> dict[str, int]:
    """Resume deterministic per-paper detail enrichment outside the cache."""
    stage_dir = _detail_stage_dir(spec, adapter)
    required_fields = tuple(spec.get("_channel_required_metadata_fields") or ())
    pending: list[tuple[dict[str, Any], Path, str]] = []
    restored = 0
    partial_restored = 0
    already_complete = 0
    for row in rows:
        if (
            abstract_is_available_or_verified(row)
            and (
                not required_fields
                or required_metadata_audit([row], required_fields)["required_metadata_complete"]
            )
        ):
            already_complete += 1
            continue
        title_key = re.sub(r"[^a-z0-9]+", " ", clean(row.get("title")).lower()).strip()
        locator = clean(row.get("url") or row.get("pdf_url"))
        checkpoint_key = f"{title_key}|{locator}"
        digest = hashlib.sha256(checkpoint_key.encode("utf-8")).hexdigest()
        path = stage_dir / f"{digest}.json"
        payload = read_json(path, {})
        saved = payload.get("paper") if isinstance(payload, dict) else None
        if (
            isinstance(saved, dict)
            and payload.get("schema_version") == 1
            and clean(payload.get("checkpoint_key")) == checkpoint_key
            and clean(saved.get("title")) == clean(row.get("title"))
        ):
            catalog_fields = {
                key: row[key]
                for key in ("track", "presentation_type", "categories")
                if key in row
            }
            catalog_metadata = dict(row.get("metadata") or {})
            for key in ("abstract", "authors", "published", "url", "pdf_url"):
                if not row.get(key) and saved.get(key):
                    row[key] = saved[key]
            saved_identifiers = saved.get("identifiers") if isinstance(saved.get("identifiers"), dict) else {}
            row_identifiers = row.get("identifiers") if isinstance(row.get("identifiers"), dict) else {}
            row["identifiers"] = {**saved_identifiers, **row_identifiers}
            saved_metadata = saved.get("metadata") if isinstance(saved.get("metadata"), dict) else {}
            row["metadata"] = {**saved_metadata, **catalog_metadata}
            row.update(catalog_fields)
            reusable = (
                abstract_is_available_or_verified(row)
                and (
                    not required_fields
                    or required_metadata_audit([row], required_fields)["required_metadata_complete"]
                )
            )
            if reusable:
                row.setdefault("metadata", {})["detail_checkpoint_reused"] = True
                restored += 1
            else:
                row.setdefault("metadata", {})["partial_detail_checkpoint_reused"] = True
                partial_restored += 1
                pending.append((row, path, checkpoint_key))
        else:
            pending.append((row, path, checkpoint_key))

    completed = 0
    partial_saved = 0
    counter_lock = threading.Lock()

    def one(item: tuple[dict[str, Any], Path, str]) -> None:
        nonlocal completed, partial_saved
        row, path, checkpoint_key = item
        try:
            enrich(row)
            row.setdefault("metadata",{}).pop("detail_error",None)
        except Exception as exc:
            row.setdefault("metadata", {})["detail_error"] = (
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )
        complete = (
            abstract_is_available_or_verified(row)
            and (
                not required_fields
                or required_metadata_audit([row], required_fields)["required_metadata_complete"]
            )
        )
        if clean(row.get("title")):
            write_json(path, {
                "schema_version": 1,
                "checkpoint_key": checkpoint_key,
                "complete": complete,
                "paper": row,
            })
        with counter_lock:
            completed += 1
            partial_saved += int(not complete)

    if pending:
        # Do not run more detail threads than the destination can serve. Waiting
        # inside HTTP slots was consuming their 30-second budget before I/O.
        limits=[concurrency_limit(service_for(row.get("url") or row.get("pdf_url") or "")) for row,_,_ in pending]
        parallel=max(1,min(int(workers),len(pending),max(limits)))
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = [pool.submit(one, item) for item in pending]
            for future in as_completed(futures):
                future.result()
    return {
        "restored": restored,
        "already_complete": already_complete,
        "partial_restored": partial_restored,
        "attempted": len(pending),
        "completed": completed,
        "partial_saved": partial_saved,
    }


def finish(
    spec: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    adapter: str,
    requests: list[dict[str, Any]],
    proof: str,
    discovered_count: int | None = None,
    authoritative_empty: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    discovered = len(rows) if discovered_count is None else int(discovered_count)
    if not rows:
        if discovered:
            raise IncompleteCatalogError(
                f"{adapter} discovered {discovered} records but produced no usable metadata"
            )
        error = AuthoritativeEmptyCatalog if authoritative_empty else IncompleteCatalogError
        raise error(
            f"{adapter} returned zero records for "
            f"{clean(spec.get('venue_id') or spec.get('venue'))} "
            f"{(spec.get('years') or ['unknown'])[0]}; "
            + ("the owning channel explicitly proved authoritative absence" if authoritative_empty else "absence was not proven")
        )
    invalid = [
        clean(row.get("title"))
        for row in rows
        if not abstract_is_available_or_verified(row)
    ]
    allow_gaps = spec.get("allow_metadata_gaps") is True
    if (invalid and not allow_gaps) or discovered != len(rows):
        raise IncompleteCatalogError(
            f"{adapter} full-metadata crawl incomplete: records={len(rows)}, "
            f"discovered={discovered}, invalid_abstracts={len(invalid)}, "
            f"examples={invalid[:5]}"
        )
    declared_fields = tuple(spec.get("_channel_required_metadata_fields") or ())
    required_fields = conference_required_fields(declared_fields, allow_metadata_gaps=allow_gaps)
    if required_fields:
        assert_required_metadata(
            clean(spec.get("venue_id") or spec.get("venue")) or adapter,
            rows,
            required_fields,
        )
    result = {
        "status": "complete", "complete_catalog": True, "exhausted": True,
        "truncated": False, "exhaustion_proof": proof, "adapter": adapter,
        "count": len(rows), "discovered_count": discovered, "requests": requests,
        "official_abstract_unavailable_count": sum(
            abstract_unavailable_verified(row) for row in rows
        ),
        "metadata_complete": not invalid and (
            not declared_fields or required_metadata_audit(rows, declared_fields)["required_metadata_complete"]
        ),
        "metadata_field_gaps": required_metadata_audit(rows, declared_fields)["missing_required_field_counts"],
        "abstract_gap_count": len(invalid),
    }
    return rows, result
