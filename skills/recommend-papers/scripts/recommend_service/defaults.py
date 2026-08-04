from __future__ import annotations

import json
from pathlib import Path
from typing import Any


DEFAULTS_PATH = Path(__file__).resolve().parents[2] / "references" / "defaults.json"


def _load_defaults() -> dict[str, Any]:
    try:
        payload = json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot load recommend-papers defaults: {DEFAULTS_PATH}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("recommend-papers defaults must be a JSON object")
    return payload


DEFAULTS = _load_defaults()
CACHE_POLICY = str(DEFAULTS["cache_policy"])
METADATA_CACHE_MAX_AGE_DAYS = int(DEFAULTS["metadata_cache_max_age_days"])
COMPREHENSIVE_PROFILE = DEFAULTS["workflow_profiles"]["comprehensive"]
METADATA_ONLY_PROFILE = DEFAULTS["workflow_profiles"]["metadata_only"]
DEFAULT_SHORTLIST_TARGET = int(COMPREHENSIVE_PROFILE["shortlist_target"])
DEFAULT_FINAL_TARGET = int(COMPREHENSIVE_PROFILE["final_target"])
DEFAULT_READING_PREFERENCE = str(DEFAULTS["reading"]["preference"])
DEFAULT_CLAUDE_WORKERS = int(DEFAULTS["reading"]["external_claude_workers"])
DEFAULT_CLAUDE_TIMEOUT_SECONDS = int(DEFAULTS["reading"]["external_claude_timeout_seconds"])
DEFAULT_BASELINE_VENUES = tuple(str(value) for value in DEFAULTS["default_scope"]["baseline_venues"])
DEFAULT_ARXIV_TRAILING_CALENDAR_MONTHS = int(DEFAULTS["default_scope"]["arxiv_trailing_calendar_months"])
DEFAULT_ADAPTIVE_CHANNEL_MINIMUM = int(DEFAULTS["default_scope"]["adaptive_channel_minimum"])
DEFAULT_ADAPTIVE_CHANNEL_MAXIMUM = int(DEFAULTS["default_scope"]["adaptive_channel_maximum"])
DEFAULT_ARXIV_CATEGORIES = tuple(str(value) for value in DEFAULTS["default_arxiv_categories"])
