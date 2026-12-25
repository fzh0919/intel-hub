"""Writing one topic of the morning brief, by the model or from the plan alone (L4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src.common.schemas import MorningSectionSummary
from src.common.topics import TOPIC_LABELS
from src.pipeline.briefing_prompts import build_morning_topic_prompts
from src.pipeline.evening_briefs import _safe_progress, _truncate_sentence
from src.pipeline.llm_client import LLMClient, SchemaValidationError

logger = logging.getLogger(__name__)


_FOLLOW_UP_LIMIT_CHARS = 120


def _align_writer_items(
    plan_stories: list[dict[str, Any]], result: Any, topic: str
) -> dict[str, Any]:
    expected = [str(story["story_code"]) for story in plan_stories]
    expected_set = set(expected)
    got: dict[str, Any] = {}
    for item in list(getattr(result, "items", []) or []):
        code = str(item.story_code).strip()
        if code in got:
            raise SchemaValidationError(f"Morning topic '{topic}' duplicate story_code {code}")
        if code not in expected_set:
            raise SchemaValidationError(f"Morning topic '{topic}' unexpected story_code {code}")
        if not str(item.headline).strip() or not str(item.brief).strip():
            raise SchemaValidationError(f"Morning topic '{topic}' empty headline/brief for {code}")
        got[code] = item
    missing = [code for code in expected if code not in got]
    if missing or len(got) != len(expected):
        raise SchemaValidationError(
            f"Morning topic '{topic}' missing story_code(s): {','.join(missing) or 'count mismatch'}")
    return got


def _build_written_item(
    story: dict[str, Any], produced: Any, *, run_key: str, topic: str
) -> dict[str, Any]:
    headline = str(produced.headline).strip()[:160]
    brief = str(produced.brief).strip()
    follow_up_of = str(story.get("follow_up_of") or "")
    major_turn = bool(story.get("major_turn"))
    if follow_up_of and not major_turn:
        clipped = _truncate_sentence(brief, limit=_FOLLOW_UP_LIMIT_CHARS)
        if clipped != brief:
            logger.info(
                "repetition truncate run_key=%s reason=follow_up_120 topic=%s story_code=%s headline=%s chars=%d",
                run_key, topic, story["story_code"], headline, len(brief),
            )
        brief = clipped
    return {
        "story_code": story["story_code"],
        "headline": headline,
        "brief": brief,
        "entry_ids": list(story["entry_ids"]),
        "storyline_key": str(story.get("storyline_key") or getattr(produced, "storyline_key", "") or "")[:80],
        "follow_up_of": follow_up_of,
        "major_turn": major_turn,
    }


async def _synthesize_topic(
    *, llm_client: LLMClient, target_date: str, topic: str,
    plan_stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
    web_context: list[dict[str, Any]], ref_ms: int,
    on_progress: Callable[[], None] | None, run_key: str,
) -> dict[str, Any]:
    entry_ids = list(dict.fromkeys(
        entry_id for story in plan_stories for entry_id in story["entry_ids"]))
    rows = [entries_by_id[entry_id] for entry_id in entry_ids if entry_id in entries_by_id]
    sys_p, usr_p = build_morning_topic_prompts(
        uk_date=target_date, topic=topic, stories=plan_stories,
        entries=rows, web_context=web_context, now_ms=ref_ms)
    result = await llm_client.complete_json(
        stage="morning_brief", system_prompt=sys_p, user_prompt=usr_p,
        schema_cls=MorningSectionSummary, max_tokens=16384)
    by_code = _align_writer_items(plan_stories, result, topic)
    items = [
        _build_written_item(story, by_code[story["story_code"]], run_key=run_key, topic=topic)
        for story in plan_stories
    ]
    overview = str(result.overview).strip() or (
        f"{TOPIC_LABELS.get(topic, topic)}方面，以下 {len(items)} 条是隔夜最值得关注的变化。")
    _safe_progress(on_progress)
    return {"topic": topic, "overview": overview, "items": items}


def _degrade_topic_from_plan(
    *, topic: str, plan_stories: list[dict[str, Any]],
    entries_by_id: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for story in plan_stories:
        rows = [entries_by_id[eid] for eid in story["entry_ids"] if eid in entries_by_id]
        summaries = [str(row.get("summary_zh") or "").strip() for row in rows]
        brief = " ".join(part for part in summaries if part)
        if not brief:
            titles = [str(row.get("title_zh") or row.get("raw_title") or "").strip() for row in rows]
            brief = " ".join(title for title in titles if title) or "详见原文条目。"
        follow_up_of = str(story.get("follow_up_of") or "")
        major_turn = bool(story.get("major_turn"))
        if follow_up_of and not major_turn:
            brief = _truncate_sentence(brief, limit=_FOLLOW_UP_LIMIT_CHARS)
        items.append({
            "story_code": story["story_code"],
            "headline": str(story.get("headline_hint") or "Untitled")[:160],
            "brief": brief,
            "entry_ids": list(story["entry_ids"]),
            "storyline_key": story.get("storyline_key") or "",
            "follow_up_of": follow_up_of,
            "major_turn": major_turn,
        })
    overview = "⚠️ 本板块 AI 综合临时降级：按晨间计划直接呈现要点。"
    return {"topic": topic, "overview": overview, "items": items}
