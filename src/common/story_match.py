"""Strict same-event matching and issue-key helpers (L0, stdlib only)."""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from functools import lru_cache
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

# Precision-first thresholds for the strict same-event rule (see ADR 0006). A looser
# "two shared entities + medium headline overlap" rule was dropped: distinct same-actor
# events commonly reach 0.35-0.55 headline similarity, so medium overlaps are left to the
# LLM planner/selection call, which sees every topic at once.
RATIO_THRESHOLD_ONE_ENTITY = 0.6
MIN_SHARED_ENTITIES = 1

_KEEP_WORD_RE = re.compile(r"[\w]+", re.UNICODE)
# Leading source attribution such as "据 Example News 报道，" inflates similarity between briefs.
_ATTRIBUTION_RE = re.compile(r"^\s*据\s*[^，,:：]{1,40}?\s*(?:报道|消息|称)\s*[，,:：]?\s*")
_ENTITY_SEP_RE = re.compile(r"[\s_\-]+")


def _strip_attribution(text: str) -> str:
    return _ATTRIBUTION_RE.sub("", text, count=1)


def _normalize_headline(text: str) -> str:
    """Lowercase NFKC headline without leading attribution, whitespace or punctuation."""
    cleaned = _strip_attribution(unicodedata.normalize("NFKC", text))
    return "".join(_KEEP_WORD_RE.findall(cleaned.lower()))


def headline_ratio(a: str, b: str) -> float:
    """Return difflib similarity of two headlines after normalization."""
    norm_a = _normalize_headline(a or "")
    norm_b = _normalize_headline(b or "")
    if not norm_a or not norm_b:
        return 0.0
    return round(difflib.SequenceMatcher(None, norm_a, norm_b).ratio(), 6)


@lru_cache(maxsize=8192)
def _clean_entity(value: str) -> str:
    """NFKC lowercase with `_`/`-`/whitespace runs collapsed (UNITED_STATES -> united states)."""
    return _ENTITY_SEP_RE.sub(" ", unicodedata.normalize("NFKC", value).lower()).strip()


def entity_groups(entities: Iterable[Any] | None) -> list[frozenset[str]]:
    """One token set per non-generic entity; a dict's canonical_id and display_name share a set."""
    groups: list[frozenset[str]] = []
    for item in entities or ():
        if isinstance(item, Mapping):
            raw_values = [str(item.get("canonical_id") or ""), str(item.get("display_name") or "")]
        elif isinstance(item, str):
            raw_values = [item]
        else:
            continue
        tokens = {cleaned for raw in raw_values if (cleaned := _clean_entity(raw))}
        if tokens and not tokens & GENERIC_ENTITIES:
            groups.append(frozenset(tokens))
    return groups


def entity_tokens(entities: Iterable[Any] | None) -> set[str]:
    """Return all non-generic lowercase entity names/ids from strings or entity dicts."""
    return {token for group in entity_groups(entities) for token in group}


def shared_entity_count(a: Iterable[Any] | None, b: Iterable[Any] | None) -> int:
    """Count distinct entities present on both sides (each entity counts once)."""
    groups_a, groups_b = entity_groups(a), entity_groups(b)
    tokens_a = {token for group in groups_a for token in group}
    tokens_b = {token for group in groups_b for token in group}
    return min(
        len({group for group in groups_a if group & tokens_b}),
        len({group for group in groups_b if group & tokens_a}),
    )


def is_same_event(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Return True when two story signatures strictly describe the same event."""
    key_a = str(a.get("storyline_key") or "").strip().lower()
    key_b = str(b.get("storyline_key") or "").strip().lower()
    if key_a and key_a == key_b:
        return True
    shared = shared_entity_count(a.get("entities"), b.get("entities"))
    if shared < MIN_SHARED_ENTITIES:
        return False
    ratio = headline_ratio(str(a.get("headline") or ""), str(b.get("headline") or ""))
    return ratio >= RATIO_THRESHOLD_ONE_ENTITY


def previous_issue_key(uk_date: str, suffix: str = "pm", *, days_back: int = 1) -> str:
    """Return the run key (`<YYYY-MM-DD>-<suffix>`) of an earlier UK calendar day."""
    cleaned_suffix = suffix.strip().lower()
    if cleaned_suffix not in ("am", "pm"):
        raise ValueError(f"unsupported issue suffix: {suffix!r}")
    prev = date.fromisoformat(uk_date.strip()) - timedelta(days=days_back)
    return f"{prev.isoformat()}-{cleaned_suffix}"
