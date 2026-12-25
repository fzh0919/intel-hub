"""The prompt of the weekly review (L4)."""

from __future__ import annotations

import json
import secrets
from typing import Any

from src.common.text_norm import wrap_untrusted
from src.common.topics import TOPIC_FALLBACK, hub_scope, topic_guide, topics_enum
from src.pipeline.briefing_packing import _safe
from src.pipeline.prompts import _READABLE_ZH_STYLE, _system_guard

_SCHEMA = (
    '{"headline": str(<=180), "changed": [{"text": str(<=200), "sources": [source id]}](3..5), '
    '"threads": [{"topic": "%s", "title": str(<=60), "story": str(<=1200), "judgement": str(<=200), '
    '"sources": [source id]}](<=3), '
    '"checks": [{"statement": statement id, "verdict": "right"|"wrong"|"open", "note": str(<=200), '
    '"sources": [source id]}], "outlook": [{"text": str(<=150), "by": str(<=20)}](3..5)}'
)


def _pack_story(source_id: str, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": source_id,
        "issue": _safe(row.get("run_key") or row.get("uk_date"), 20),
        "topic": row.get("topic") or TOPIC_FALLBACK,
        "headline": _safe(row.get("headline"), 160),
        "storyline_key": _safe(row.get("storyline_key"), 80),
        "facts": _safe(row.get("facts_text"), 900),
        "perspectives": _safe(row.get("perspectives_text"), 500),
    }


def _pack_entry(source_id: str, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": source_id,
        "topic": row.get("topic") or TOPIC_FALLBACK,
        "headline": _safe(row.get("title_zh"), 200),
        "facts": _safe(row.get("summary_zh"), 400),
        "score": row.get("importance_score"),
    }


def build_weekly_prompts(
    *,
    week_key: str,
    stories: dict[str, dict[str, Any]],
    entries: dict[str, dict[str, Any]],
    statements: dict[str, str],
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build the prompt; stories and entries are keyed by source id, last week's statements by statement id."""
    nonce = secrets.token_hex(6)
    payload = {
        "stories_chronological": [_pack_story(key, row) for key, row in stories.items()],
        "other_entries": [_pack_entry(key, row) for key, row in entries.items()],
        "statements_of_last_review": [{"statement": key, "text": _safe(text, 400)} for key, text in statements.items()],
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    check_rule = (
        "checks: judge EVERY statement of statements_of_last_review against this week's sources. right = this week's "
        "sources show it happened or held; wrong = they contradict it, and note says plainly what happened instead; "
        "open = nothing in the sources settles it. right and wrong need at least one source id. Be strict with "
        "yourself: a statement that was only half right is wrong. "
        if statements else "checks: always [] this week, because there is no earlier review to check. ")
    system = _system_guard(nonce, _SCHEMA % topics_enum(), now_ms=now_ms)
    user = (
        f"Write the {week_key} Weekly Review of a personal {hub_scope()} intelligence hub. The reader has already seen "
        "the daily briefings, so do not list daily items again. "
        "changed: what is different from a week ago, one concrete sentence each. "
        "threads: the three lines that mattered most, each threaded across days in chronological order: what started "
        "it, what turned, where it stands on the last day. judgement: one sentence on where it is heading that can "
        f"later turn out right or wrong. {topic_guide()}"
        f"{check_rule}"
        "outlook: what to watch next week, each item worded so that a reader can say afterwards whether it happened; "
        "by = the date or day it is due, empty when the sources give none. "
        "sources: ids copied from the source fields, never invented; every change and every thread needs at least one. "
        "Copy numbers as the sources state them; sentences with a number that no source contains get deleted. "
        f"{_READABLE_ZH_STYLE} No invented facts. Output JSON only.\n\n{wrapped}"
    )
    return system, user
