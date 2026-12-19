"""Strict same-event matching and issue-key helpers (L0, stdlib only)."""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from typing import Any

# Shared entity names that never count as evidence of the same event.
GENERIC_ENTITIES: frozenset[str] = frozenset(
    {
        "us",
        "usa",
        "u.s.",
        "united states",
        "united states of america",
        "america",
        "uk",
        "u.k.",
        "united kingdom",
        "britain",
        "great britain",
        "british",
        "eu",
        "european union",
        "europe",
        "china",
        "chinese",
        "ai",
        "artificial intelligence",
        "government",
        "congress",
        "parliament",
        "senate",
        "white house",
        "president",
        "prime minister",
        "ministry",
    }
)

# Thresholds for the strict same-event rule (see docs/plans and ADR 0006).
RATIO_THRESHOLD_TWO_ENTITIES = 0.35
RATIO_THRESHOLD_ONE_ENTITY = 0.6
MIN_SHARED_ENTITIES = 1
MIN_SHARED_ENTITIES_STRICT = 2

_KEEP_WORD_RE = re.compile(r"[\w]+", re.UNICODE)


def _normalize_headline(text: str) -> str:
    """Lowercase NFKC headline with whitespace and punctuation removed."""
    return "".join(_KEEP_WORD_RE.findall(unicodedata.normalize("NFKC", text).lower()))


def headline_ratio(a: str, b: str) -> float:
    """Return difflib similarity of two headlines after normalization."""
    norm_a = _normalize_headline(a or "")
    norm_b = _normalize_headline(b or "")
    if not norm_a or not norm_b:
        return 0.0
    return round(difflib.SequenceMatcher(None, norm_a, norm_b).ratio(), 6)


def _clean_entity(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).strip().lower())


def entity_tokens(entities: Iterable[Any] | None) -> set[str]:
    """Return non-generic lowercase entity names/ids from strings or entity dicts."""
    out: set[str] = set()
    for item in entities or ():
        if isinstance(item, Mapping):
            raw_values = [str(item.get("canonical_id") or ""), str(item.get("display_name") or "")]
        elif isinstance(item, str):
            raw_values = [item]
        else:
            continue
        for raw in raw_values:
            cleaned = _clean_entity(raw)
            if cleaned and cleaned not in GENERIC_ENTITIES:
                out.add(cleaned)
    return out


def is_same_event(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Return True when two story signatures strictly describe the same event."""
    key_a = str(a.get("storyline_key") or "").strip().lower()
    key_b = str(b.get("storyline_key") or "").strip().lower()
    if key_a and key_a == key_b:
        return True
    shared = entity_tokens(a.get("entities")) & entity_tokens(b.get("entities"))
    ratio = headline_ratio(str(a.get("headline") or ""), str(b.get("headline") or ""))
    if len(shared) >= MIN_SHARED_ENTITIES_STRICT and ratio >= RATIO_THRESHOLD_TWO_ENTITIES:
        return True
    if len(shared) >= MIN_SHARED_ENTITIES and ratio >= RATIO_THRESHOLD_ONE_ENTITY:
        return True
    return False


def previous_issue_key(uk_date: str, suffix: str = "pm") -> str:
    """Return the previous UK calendar day's run key (`<YYYY-MM-DD>-<suffix>`)."""
    cleaned_suffix = suffix.strip().lower()
    if cleaned_suffix not in ("am", "pm"):
        raise ValueError(f"unsupported issue suffix: {suffix!r}")
    prev = date.fromisoformat(uk_date.strip()) - timedelta(days=1)
    return f"{prev.isoformat()}-{cleaned_suffix}"
