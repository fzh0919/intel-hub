"""The morning brief's use of the editor desk: candidate pools, the plan, stats and topic writing (L4)."""

from __future__ import annotations

from typing import Any

from src.common.story_match import is_same_event
from src.common.topics import ACTIVE_TOPICS
from src.config import RankingConfig
from src.engine.ranking import Placed, morning_pick, trim_candidates
from src.pipeline.briefing_packing import MORNING_POOL_PER_TOPIC
from src.pipeline.candidate_pool import FETCH_FACTOR, _by_active_topic, _cap_per_source
from src.pipeline.desk_flow import DeskResult, desk_stats, run_desk_flow
from src.pipeline.llm_client import LLMClient
from src.pipeline.morning_plan import (
    MAX_STORIES_PER_TOPIC, _drop, _entry_signature, _memory_signature, _plan_stats, _previous_pm_cutoff,
    is_ordinary_follow_up,
)
from src.pipeline.morning_writer import _synthesize_topic

# Entries one writer call reads for a desk topic, so that the prompt budget never starves its last stories.
_WRITER_ENTRIES = 12

ByTopic = dict[str, list[dict[str, Any]]]


def desk_pool(by_topic: ByTopic, now_ms: int) -> ByTopic:
    """Keep only the reports the desk will read, so that only those are loaded in full."""
    rows = trim_candidates([row for rows in by_topic.values() for row in rows], now_ms=now_ms)
    return _by_active_topic(
        {topic: [row for row in rows if row.get("topic") == topic] for topic in ACTIVE_TOPICS})


def old_pool(by_topic: ByTopic, source_soft_cap: int | None) -> ByTopic:
    """Cut the desk's wide fetch down to what the old planner reads."""
    return {
        topic: _cap_per_source(rows[: MORNING_POOL_PER_TOPIC * FETCH_FACTOR], source_soft_cap, MORNING_POOL_PER_TOPIC)
        for topic, rows in by_topic.items()
    }


def _drop_reported(
    placed: list[Placed], memory: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
    *, run_key: str, target_date: str,
) -> list[Placed]:
    """Without the model's check: drop events whose newest report is old and matches an earlier story."""
    cutoff = _previous_pm_cutoff(memory, target_date)
    if cutoff is None:
        return placed
    reported = [_memory_signature(item) for item in memory]
    kept: list[Placed] = []
    for item in placed:
        signatures = [_entry_signature(entries_by_id[i]) for i in item.event.entry_ids if i in entries_by_id]
        if item.event.newest_ms < cutoff and any(is_same_event(new, old) for new in signatures for old in reported):
            _drop(run_key, "stale_memory", item.event.fact)
            continue
        kept.append(item)
    return kept


def _story(item: Placed, result: DeskResult) -> dict[str, Any]:
    event, decision = item.event, result.decisions.get(item.event.lead_id)
    return {
        "topic": event.topic,
        "entry_ids": list(event.entry_ids[:10]),
        "headline_hint": event.fact[:160],
        "storyline_key": decision.storyline_key[:80] if decision else "",
        "follow_up_of": decision.follow_up_of if decision else "",
        "major_turn": bool(decision and decision.major_turn),
        "desk": desk_stats(item),
    }


def _by_section(picked: list[Placed], result: DeskResult) -> ByTopic:
    """Group by section, keep score order with ordinary follow-ups last, and assign M1..Mn."""
    by_topic: ByTopic = {}
    total = 0
    for topic in ACTIVE_TOPICS:
        stories = [_story(item, result) for item in picked if item.event.topic == topic]
        stories.sort(key=is_ordinary_follow_up)  # stable
        for story in stories:
            total += 1
            story["story_code"] = f"M{total}"
        by_topic[topic] = stories
    return by_topic


async def build_desk_outcome(
    llm_client: LLMClient, by_topic: ByTopic, memory: list[dict[str, Any]], *, ranking: RankingConfig,
    run_key: str, target_date: str, max_total_stories: int, now_ms: int,
) -> dict[str, Any] | None:
    """Return the plan in the old planner's shape; None means: use the old planner."""
    result = await run_desk_flow(
        llm_client, by_topic, memory, ranking=ranking, stage="morning_plan", now_ms=now_ms)
    if result is None:
        return None
    placed, stale = result.placed, 0
    if not result.checked:
        entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
        placed = _drop_reported(placed, memory, entries_by_id, run_key=run_key, target_date=target_date)
        stale = len(result.placed) - len(placed)
    chosen = morning_pick(placed)
    picked = chosen[: int(max_total_stories)]
    for item in chosen[len(picked):]:
        _drop(run_key, "total_cap", item.event.fact)
    plan_by_topic = _by_section(picked, result)
    skipped = sum(made.skip for made in result.decisions.values()) + len(chosen) - len(picked)
    stats = _plan_stats(
        plan_by_topic, skipped=skipped, dropped=skipped + stale, stale_dropped=stale,
        merged=sum(len(item.event.entry_ids) - 1 for item in picked))
    return {"by_topic": plan_by_topic, "planner_fallback": False, "stats": stats}


async def write_topic(
    *, llm_client: LLMClient, plan_stories: list[dict[str, Any]], **kwargs: Any,
) -> dict[str, Any]:
    """Write a topic. A desk topic may exceed the writer's five stories, so it is written in parts."""
    if not any("desk" in story for story in plan_stories):
        return await _synthesize_topic(llm_client=llm_client, plan_stories=plan_stories, **kwargs)
    parts: list[dict[str, Any]] = []
    for start in range(0, len(plan_stories), MAX_STORIES_PER_TOPIC):
        chunk = plan_stories[start : start + MAX_STORIES_PER_TOPIC]
        keep = _WRITER_ENTRIES // len(chunk)
        short = [{**story, "entry_ids": story["entry_ids"][:keep]} for story in chunk]
        part = await _synthesize_topic(llm_client=llm_client, plan_stories=short, **kwargs)
        for item, story in zip(part["items"], chunk, strict=True):
            item["entry_ids"] = list(story["entry_ids"])  # sources and evidence use all of them
        parts.append(part)
    # The first part holds the highest ranked stories, so its overview stands for the section.
    return {**parts[0], "items": [item for part in parts for item in part["items"]]}


def attach_desk_stats(sections: list[dict[str, Any]], plan_by_topic: ByTopic) -> None:
    """Give each written story the desk's rating, to be saved with it."""
    stats = {story["story_code"]: story["desk"] for rows in plan_by_topic.values() for story in rows if "desk" in story}
    for section in sections:
        for item in section["items"]:
            if item["story_code"] in stats:
                item["enrichment_stats"] = {"desk": stats[item["story_code"]]}
