"""Morning cross-topic planner: one LLM plan call, deterministic validation and fallback (L4)."""

from __future__ import annotations

import logging
from typing import Any

from src.engine.preferences import overlooked, rank_of
from src.common.schemas import MorningPlan
from src.common.topics import ACTIVE_TOPICS, topic_cap, topic_priority
from src.common.story_match import is_same_event, previous_issue_key
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.pipeline.briefing_prompts import build_morning_plan_prompts
from src.pipeline.llm_client import SchemaValidationError, TransientLLMError

logger = logging.getLogger(__name__)
PLANNER_FAILURES = (
    QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError,
)
MAX_STORIES_PER_TOPIC = 5
# Higher priority wins when the same event is placed in more than one topic.


def _drop(run_key: str, reason: str, headline: str) -> None:
    logger.info("repetition drop run_key=%s reason=%s headline=%s", run_key, reason, headline)


def _merge(run_key: str, reason: str, headline: str, target: str) -> None:
    logger.info(
        "repetition merge run_key=%s reason=%s headline=%s target=%s",
        run_key, reason, headline, target,
    )


def _as_dict(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    return dict(item) if isinstance(item, dict) else {}


def is_ordinary_follow_up(story: dict[str, Any]) -> bool:
    """True for a follow-up story that renders as a one-line increment."""
    return bool(story.get("follow_up_of")) and not bool(story.get("major_turn"))


def _clean_entry_ids(raw_ids: Any, allowed_ids: set[int], used_ids: set[int]) -> tuple[list[int], list[int]]:
    candidates: list[int] = []
    for value in raw_ids if isinstance(raw_ids, (list, tuple)) else []:
        try:
            entry_id = int(value)
        except (TypeError, ValueError):
            continue
        if entry_id in allowed_ids and entry_id not in candidates:
            candidates.append(entry_id)
    candidates = candidates[:10]
    kept = [entry_id for entry_id in candidates if entry_id not in used_ids]
    duplicates = [entry_id for entry_id in candidates if entry_id in used_ids]
    return kept, duplicates


def _validate_story_item(
    data: dict[str, Any], *, run_key: str, allowed_ids: set[int],
    used_ids: set[int], memory_refs: set[str],
) -> tuple[dict[str, Any] | None, bool]:
    topic = str(data.get("topic") or "").strip()
    headline = str(data.get("headline_hint") or "").strip()[:160]
    if topic not in ACTIVE_TOPICS:
        logger.warning("morning plan invalid topic run_key=%s topic=%r headline=%s", run_key, topic, headline)
        _drop(run_key, "invalid_topic", headline or "<empty>")
        return None, True
    kept, duplicates = _clean_entry_ids(data.get("entry_ids"), allowed_ids, used_ids)
    if duplicates:
        logger.warning(
            "morning plan duplicate entry_id run_key=%s headline=%s entry_ids=%s",
            run_key, headline, duplicates,
        )
    if not kept:
        reason = "duplicate_entry_ids" if duplicates else "no_valid_entry_ids"
        _drop(run_key, reason, headline or "<empty>")
        return None, True
    follow = str(data.get("follow_up_of") or "").strip()[:60]
    if follow and follow not in memory_refs:
        logger.warning(
            "morning plan invalid follow_up_of run_key=%s headline=%s follow_up_of=%s; treating as new",
            run_key, headline or "<empty>", follow,
        )
        follow = ""
    used_ids.update(kept)
    return {
        "topic": topic,
        "entry_ids": kept,
        "headline_hint": headline or "Untitled",
        "storyline_key": str(data.get("storyline_key") or "").strip()[:80],
        "follow_up_of": follow,
        "major_turn": bool(data.get("major_turn")) if follow else False,
    }, False


def _order_cap_and_code(
    cleaned: list[dict[str, Any]], run_key: str, max_total_stories: int
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Order topics, put ordinary follow-ups last, apply caps and assign M1..Mn."""
    by_topic: dict[str, list[dict[str, Any]]] = {topic: [] for topic in ACTIVE_TOPICS}
    skipped = 0
    for topic in ACTIVE_TOPICS:
        group = [story for story in cleaned if story.get("topic") == topic]
        normal = [story for story in group if not is_ordinary_follow_up(story)]
        follows = [story for story in group if is_ordinary_follow_up(story)]
        ordered = normal + follows
        cap = topic_cap(topic, MAX_STORIES_PER_TOPIC)
        for extra in ordered[cap:]:
            _drop(run_key, "topic_cap", str(extra.get("headline_hint") or ""))
            skipped += 1
        by_topic[topic] = ordered[:cap]
    total = 0
    for topic in ACTIVE_TOPICS:
        kept: list[dict[str, Any]] = []
        for story in by_topic[topic]:
            if total >= int(max_total_stories):
                _drop(run_key, "total_cap", str(story.get("headline_hint") or ""))
                skipped += 1
                continue
            total += 1
            story["story_code"] = f"M{total}"
            kept.append(story)
        by_topic[topic] = kept
    return by_topic, skipped


def validate_plan_stories(
    items: list[Any],
    *,
    run_key: str,
    allowed_ids: set[int],
    memory_refs: set[str],
    max_total_stories: int = 16,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Validate planner output deterministically and return (by_topic, skipped count)."""
    used_ids: set[int] = set()
    cleaned: list[dict[str, Any]] = []
    skipped = 0
    for raw in items:
        story, was_skipped = _validate_story_item(
            _as_dict(raw), run_key=run_key, allowed_ids=allowed_ids,
            used_ids=used_ids, memory_refs=memory_refs,
        )
        if was_skipped or story is None:
            skipped += 1
            continue
        cleaned.append(story)
    by_topic, cap_skipped = _order_cap_and_code(cleaned, run_key, max_total_stories)
    return by_topic, skipped + cap_skipped


def _entry_headline(row: dict[str, Any]) -> str:
    return str(row.get("title_zh") or row.get("raw_title") or row.get("title") or "").strip()


def _entry_signature(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "headline": _entry_headline(row),
        "storyline_key": str(row.get("storyline_key") or row.get("story_cluster_key") or ""),
        "entities": row.get("entities") or [],
    }


def _memory_signature(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "headline": str(item.get("headline") or ""),
        "storyline_key": str(item.get("storyline_key") or ""),
        "entities": item.get("entities") or [],
    }


def _entry_story(row: dict[str, Any]) -> dict[str, Any]:
    return {"topic": row["topic"], "entry_ids": [int(row["id"])], "headline_hint": _entry_headline(row)[:160]}


def _previous_pm_cutoff(memory: list[dict[str, Any]], target_date: str) -> int | None:
    pm_key = previous_issue_key(target_date, "pm")
    stamps: list[int] = []
    for item in memory:
        run_key = str(item.get("run_key") or str(item.get("ref") or "").partition(":")[0])
        if run_key != pm_key:
            continue
        try:
            stamp = int(item.get("created_at_ms") or 0)
        except (TypeError, ValueError):
            continue
        if stamp > 0:
            stamps.append(stamp)
    return max(stamps) if stamps else None


def _filter_stale_entries(
    by_topic: dict[str, list[dict[str, Any]]], memory: list[dict[str, Any]],
    cutoff: int | None, run_key: str,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    kept: dict[str, list[dict[str, Any]]] = {topic: [] for topic in ACTIVE_TOPICS}
    stale_dropped = 0
    if cutoff is None or not memory:
        for topic in ACTIVE_TOPICS:
            kept[topic] = list(by_topic.get(topic) or [])
        return kept, stale_dropped
    memory_sigs = [_memory_signature(item) for item in memory]
    for topic in ACTIVE_TOPICS:
        for row in by_topic.get(topic) or []:
            signature = _entry_signature(row)
            published = int(row.get("published_at_ms") or 0)
            if published < cutoff and any(is_same_event(signature, memo) for memo in memory_sigs):
                _drop(run_key, "stale_memory", signature["headline"] or f"#{row.get('id')}")
                stale_dropped += 1
                continue
            kept[topic].append(row)
    return kept, stale_dropped


def _row_rank(row: dict[str, Any]) -> tuple[float, int, int]:
    return (
        -rank_of(row),
        -int(row.get("published_at_ms") or 0),
        int(row.get("id") or 0),
    )


def _merge_strict_clusters(
    by_topic: dict[str, list[dict[str, Any]]], run_key: str, merged_counter: list[int]
) -> list[dict[str, Any]]:
    clusters: list[dict[str, Any]] = []
    for topic in topic_priority():
        for row in sorted(by_topic.get(topic) or [], key=_row_rank):
            signature = _entry_signature(row)
            headline = signature["headline"] or f"#{row.get('id')}"
            matched = next(
                (cluster for cluster in clusters
                 if any(is_same_event(signature, member) for member in cluster["signatures"])),
                None,
            )
            if matched is not None:
                entry_id = int(row["id"])
                if entry_id not in matched["entry_ids"] and len(matched["entry_ids"]) < 10:
                    matched["entry_ids"].append(entry_id)
                    matched["signatures"].append(signature)
                reason = "cross_topic_merge" if matched["topic"] != topic else "same_topic_merge"
                _merge(run_key, reason, headline, str(matched["headline_hint"]))
                merged_counter[0] += 1
                continue
            clusters.append({
                "topic": topic,
                "entry_ids": [int(row["id"])],
                "headline_hint": headline[:160],
                "storyline_key": signature["storyline_key"][:80],
                "follow_up_of": "",
                "major_turn": False,
                "signatures": [signature],
            })
    return [{key: value for key, value in cluster.items() if key != "signatures"}
            for cluster in clusters]


def _plan_stats(
    by_topic: dict[str, list[dict[str, Any]]], *, skipped: int, dropped: int,
    stale_dropped: int, merged: int,
) -> dict[str, int]:
    stories = [story for topic in ACTIVE_TOPICS for story in (by_topic.get(topic) or [])]
    return {
        "planned": len(stories),
        "skipped": skipped,
        "follow_up": sum(1 for story in stories if is_ordinary_follow_up(story)),
        "major_turn": sum(1 for story in stories if story.get("major_turn")),
        "dropped": dropped,
        "stale_dropped": stale_dropped,
        "in_run_merged": merged,
    }


def _fallback_plan(
    *, run_key: str, target_date: str, by_topic: dict[str, list[dict[str, Any]]],
    memory: list[dict[str, Any]], max_total_stories: int,
) -> dict[str, Any]:
    cutoff = _previous_pm_cutoff(memory, target_date)
    kept_rows, stale_dropped = _filter_stale_entries(by_topic, memory, cutoff, run_key)
    merged_counter = [0]
    cleaned = _merge_strict_clusters(kept_rows, run_key, merged_counter)
    plan_by_topic, skipped = _order_cap_and_code(cleaned, run_key, max_total_stories)
    stats = _plan_stats(
        plan_by_topic, skipped=skipped, dropped=stale_dropped + skipped,
        stale_dropped=stale_dropped, merged=merged_counter[0],
    )
    return {"by_topic": plan_by_topic, "planner_fallback": True, "stats": stats}


async def build_morning_plan(
    *,
    llm_client: Any,
    run_key: str,
    target_date: str,
    by_topic: dict[str, list[dict[str, Any]]],
    memory: list[dict[str, Any]],
    max_total_stories: int = 16,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run the planner LLM call; fall back deterministically on any planner failure."""
    allowed_ids = {int(row["id"]) for rows in by_topic.values() for row in (rows or [])}
    memory_refs = {str(item.get("ref")) for item in memory if str(item.get("ref") or "").strip()}
    try:
        system, user = build_morning_plan_prompts(
            uk_date=target_date, by_topic=by_topic, reported_memory=memory,
            max_total_stories=max_total_stories, now_ms=now_ms,
        )
        result = await llm_client.complete_json(
            stage="morning_plan", system_prompt=system, user_prompt=user,
            schema_cls=MorningPlan, max_tokens=8192,
        )
        stories = [_as_dict(story) for story in getattr(result, "stories", []) or []]
        if stories:
            missed = overlooked(by_topic, [story.get("entry_ids") or [] for story in stories])
            stories = [*(_entry_story(row) for row in missed), *stories]
        plan_by_topic, skipped = validate_plan_stories(
            stories,
            run_key=run_key, allowed_ids=allowed_ids,
            memory_refs=memory_refs, max_total_stories=max_total_stories,
        )
        stats = _plan_stats(
            plan_by_topic, skipped=skipped, dropped=skipped,
            stale_dropped=0, merged=0,
        )
        return {"by_topic": plan_by_topic, "planner_fallback": False, "stats": stats}
    except PLANNER_FAILURES as exc:
        logger.warning(
            "morning plan failed run_key=%s (%s): %s; using deterministic fallback",
            run_key, type(exc).__name__, exc,
        )
        return _fallback_plan(
            run_key=run_key, target_date=target_date, by_topic=by_topic,
            memory=memory, max_total_stories=max_total_stories,
        )
