"""Evidence packing helpers and the Evening brief prompt (L4, split out of briefing_prompts)."""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

from src.common.issue_clock import issue_time
from src.common.leans import lean_of
from src.common.topics import ACTIVE_TOPICS, TOPIC_FALLBACK
from src.common.text_norm import scrub_untrusted_tags, wrap_untrusted
from src.common.time_utils import ms_to_iso_uk
from src.pipeline.prompts import _READABLE_ZH_STYLE, _system_guard

logger = logging.getLogger(__name__)
_ENTRY_BUDGET = 30_000
MORNING_POOL_PER_TOPIC = 20


def _safe(value: Any, limit: int = 200) -> str:
    return scrub_untrusted_tags(str(value or ""))[:limit]


def _uk(ms: Any) -> str:
    try:
        return ms_to_iso_uk(int(ms))
    except (TypeError, ValueError):
        return "unknown"


def reader_rules(by_topic: dict[str, list[dict[str, Any]]]) -> str:
    """Explain the reader's marks on candidates, if there are any. The names behind them stay local."""
    rows = [row for topic_rows in by_topic.values() for row in topic_rows]
    rules = ""
    if any(row.get("followed") for row in rows):
        rules += (
            "Entries marked reader_follows match something the reader follows: treat them as 2 points more "
            "important, but keep at least 3 important stories without that mark. ")
    if any(row.get("muted") for row in rows):
        rules += "Entries marked brief_only may only appear as a brief or one-line story. "
    return rules


def lean_rule(rows: list[dict[str, Any]]) -> str:
    """Ask for the left/right difference, but only when both sides are among the sources."""
    if not {"left", "right"} <= {lean_of(row.get("source_id")) for row in rows}:
        return ""
    return (
        "source_lean is a rough label of the outlet (US scale), not of the article, and no evidence for anything. "
        "When left and right outlets report the SAME event and really differ in claims or emphasis, add ONE sentence "
        "that names the outlets and says what each stresses; otherwise do not mention leaning at all. "
        "Never guess an outlet's view from its label. ")


def _pack_item(
    row: dict[str, Any],
    *,
    summary_chars: int = 600,
    body_chars: int = 0,
    key_claims_limit: int = 5,
    claim_chars: int = 220,
) -> dict[str, Any]:
    """Compact and scrub one local intel row into its prompt-payload shape."""
    item = {
        "intel_id": row.get("id") or row.get("intel_id"),
        "topic": row.get("topic") or TOPIC_FALLBACK,
        "title_zh": _safe(row.get("title_zh") or row.get("title"), 200),
        "summary_zh": _safe(row.get("summary_zh"), summary_chars),
        "key_claims": [_safe(c, claim_chars) for c in (row.get("key_claims") or [])[:key_claims_limit]],
        "stance": row.get("stance", "INFO"),
        "score": row.get("importance_score"),
        "source_id": _safe(row.get("source_id"), 80),
        "source_type": _safe(row.get("source_type"), 40),
        "published_local": _uk(row.get("published_at_ms")),
        "url": _safe(row.get("url"), 400),
        "storyline_key": _safe(row.get("storyline_key"), 80),
    }
    if row.get("followed"):
        item["reader_follows"] = True
    if row.get("muted"):
        item["brief_only"] = True
    if body_chars:
        item["raw_text"] = _safe(row.get("raw_text"), body_chars)
        # Only writers get full texts; prompts that select stories never see the label.
        if lean := lean_of(row.get("source_id")):
            item["source_lean"] = lean
    quotes = [_safe(quote, 240) for quote in (row.get("quotes") or [])[:4]]
    if quotes:
        item["quotes"] = quotes
    return item


def _packed_size(item: dict[str, Any]) -> int:
    return len(json.dumps(item, ensure_ascii=False))


def _pack_entries(
    rows: list[dict[str, Any]],
    *,
    limit: int,
    summary_chars: int = 600,
    body_chars: int = 0,
    budget: int = _ENTRY_BUDGET,
    key_claims_limit: int = 5,
    claim_chars: int = 220,
) -> list[dict[str, Any]]:
    """Compact and scrub local intel rows, respecting a total character budget."""
    packed: list[dict[str, Any]] = []
    used = 0
    for row in rows[:limit]:
        item = _pack_item(
            row, summary_chars=summary_chars, body_chars=body_chars,
            key_claims_limit=key_claims_limit, claim_chars=claim_chars,
        )
        size = _packed_size(item)
        if used + size > budget and packed:
            break
        packed.append(item)
        used += size
    return packed


def _pack_entries_fair(
    by_topic: dict[str, list[dict[str, Any]]],
    *,
    budget: int = 110_000,
    limit_per_topic: int = 25,
    summary_chars: int = 450,
    key_claims_limit: int = 3,
    claim_chars: int = 160,
) -> list[dict[str, Any]]:
    """Pack entries under one global budget, fairly across stocked topics.

    Pass 1 gives every stocked topic ``budget // n_active``; pass 2 round-robins
    the leftover to topics that did not fill their quota or exhaust their rows,
    so a long early topic cannot starve the last topic (tech_ai) to zero.
    """
    active = [topic for topic in ACTIVE_TOPICS if by_topic.get(topic)]
    if not active:
        return []
    quota = budget // len(active)
    rows_by = {t: (by_topic.get(t) or [])[:limit_per_topic] for t in active}
    packed_by: dict[str, list[dict[str, Any]]] = {t: [] for t in active}
    used_by: dict[str, int] = {t: 0 for t in active}
    for topic in active:  # pass 1: per-topic quota
        for row in rows_by[topic]:
            item = _pack_item(
                row, summary_chars=summary_chars,
                key_claims_limit=key_claims_limit, claim_chars=claim_chars,
            )
            size = _packed_size(item)
            if packed_by[topic] and used_by[topic] + size > quota:
                break
            packed_by[topic].append(item)
            used_by[topic] += size
    leftover = budget - sum(used_by.values())
    while leftover > 0:  # pass 2: round-robin the remainder to unfilled topics
        progressed = False
        for topic in active:
            idx = len(packed_by[topic])
            if idx >= len(rows_by[topic]):
                continue
            item = _pack_item(
                rows_by[topic][idx], summary_chars=summary_chars,
                key_claims_limit=key_claims_limit, claim_chars=claim_chars,
            )
            size = _packed_size(item)
            if size > leftover:
                continue
            packed_by[topic].append(item)
            used_by[topic] += size
            leftover -= size
            progressed = True
        if not progressed:
            break
    logger.info(
        "evening selection packed entries per topic: %s (budget=%d used=%d)",
        {t: len(packed_by[t]) for t in active}, budget, budget - leftover,
    )
    return [{"topic": t, "entries": packed_by[t]} for t in active]


def build_brief_story_prompts(
    *,
    uk_date: str,
    topic: str,
    headline_hint: str,
    entries: list[dict[str, Any]],
    now_ms: int | None = None,
    follow_up: bool = False,
) -> tuple[str, str]:
    """Build one compact Evening brief prompt reusing extracted summaries (no web evidence)."""
    nonce = secrets.token_hex(6)
    payload = {
        "uk_date": uk_date,
        "topic": topic or TOPIC_FALLBACK,
        "headline_hint": _safe(headline_hint, 160),
        "entries": _pack_entries(entries or [], limit=3, summary_chars=700),
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = '{"headline": str(<=120), "brief": str(<=600)}'
    system = _system_guard(nonce, schema, now_ms=now_ms)
    follow_up_note = (
        "This is a follow-up of a previously reported story: write ONLY the increment "
        "(new facts since the prior story, never repeat background), in <=120 characters. "
        if follow_up else ""
    )
    user = (
        f"Write one compact brief for the {uk_date} {issue_time('evening')} Evening Digest, topic '{topic}'. "
        f"{_READABLE_ZH_STYLE} "
        "Condense ONLY the provided entries into a brief of at most 5 sentences "
        "(<=5 句, 5 sentences): use only concrete facts, numbers and dates that literally "
        "appear in the entries; never invent or embellish anything, and write no advice, "
        "recommendations or predictions (不写建议). Attribute one-sided claims as 据 X 称 / "
        "官方表示. The headline must attribute the source as 据 X 报道 when a single outlet "
        "is the source. "
        f"{follow_up_note}"
        "Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user
