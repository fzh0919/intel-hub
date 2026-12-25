"""Stage 3 Evening Deep Digest: selection, 3-way enrichment, dossiers, Telegram (L4)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path
from typing import Any

from src.common.issue_clock import issue_time
from src.common.schemas import EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem
from src.common.topics import ACTIVE_TOPICS
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.engine.event_pool import with_related
from src.engine.preferences import is_muted, overlooked
from src.config import RankingConfig
from src.pipeline.briefing_html import (
    build_funnel_stats, format_html_link, render_evening_issue,
    safe_http_url, split_telegram_html, strip_html_tags,
)
from src.pipeline.briefing_prompts import build_evening_selection_prompts
from src.pipeline.candidate_pool import _load_candidate_pool
from src.pipeline.drafts import IssueDraft
from src.pipeline.evening_desk import load_desk_pool, select_with_desk
from src.pipeline.evening_briefs import (
    _LLM_FAILURES, _deterministic_item, _safe_progress, _story_links,
    normalize_plan, run_briefs,
)
from src.pipeline.evening_dossiers import _run_dossiers
from src.pipeline.evening_render import (
    _esc, _legacy_pm_resume, _render_markdown, _resume_existing_digest, _topic_chunks,
    is_ordinary_follow_up,
)
from src.pipeline.evidence import review_story
from src.pipeline.html_options import DEFAULT_HTML_OPTIONS, HtmlOptions
from src.pipeline.llm_client import LLMClient
from src.pipeline.photo_curator import curate_evening_photos
from src.pipeline.story_enricher import enrich_evening_stories
from src.storage.db.state_repo import StateRepo
from src.pipeline.story_repetition import (
    continue_storyline, dedupe_in_run, filter_repeats, load_reported_memory, previous_pm_cutoff_ms, validate_follow_ups,
)

logger = logging.getLogger(__name__)

def _normalize_run_key(uk_date: str | None, ref_ms: int, suffix: str) -> tuple[str, str]:
    """Return (run_key, plain_date) accepting either YYYY-MM-DD or the full suffixed key."""
    raw = (uk_date or ms_to_uk_date(ref_ms)).strip()
    return (raw, raw[: -len(suffix)]) if raw.endswith(suffix) else (f"{raw}{suffix}", raw)

_FALLBACK_BRIEFS_PER_TOPIC = 3

def _fallback_plan(by_topic: dict[str, list[dict[str, Any]]], min_per_topic: int) -> list[EveningStoryPlanItem]:
    """Selection-LLM failure plan: deep rows first, then briefs. Every item is flagged rule_only so any
    item that normalize_plan demotes/reorders into the brief tier still makes zero LLM calls (deep ignores it)."""
    deep_n = max(1, min_per_topic)
    items: list[EveningStoryPlanItem] = []
    for topic in ACTIVE_TOPICS:
        rows = by_topic.get(topic) or []
        items.extend(_deterministic_item(topic, row).model_copy(update={"rule_only": True})
                     for row in rows[:deep_n])
        items.extend(_deterministic_item(topic, row).model_copy(update={"tier": "brief", "rule_only": True})
                     for row in rows[deep_n: deep_n + _FALLBACK_BRIEFS_PER_TOPIC])
    return items

async def _finalize_evening(
    *, run_key: str, target_date: str, ref_ms: int, stories: list[dict[str, Any]],
    resolved_entries: dict[int, dict[str, Any]], story_repo: Any | None,
    digest_repo: Any, markdown_archive: Any, enrichment_stats: dict[str, Any],
    options: HtmlOptions, llm_client: LLMClient | None = None, concurrency: int = 3,
    enriched_by_code: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    raw_repo: Any | None = None, phase_deadline_mono: float | None = None,
    notes: dict[str, Any] | None = None) -> dict[str, Any]:
    also_used = _attach_desk(stories, notes or {})  # before the stories are saved
    full_md = _render_markdown(run_key, stories)
    archive_path = markdown_archive.write_daily(run_key, full_md)
    full_chunks = [chunk for position, topic in enumerate(ACTIVE_TOPICS, start=1)
                   for chunk in _topic_chunks(topic, position, target_date, [s for s in stories if s["topic"] == topic])]
    chunks, html_path = full_chunks, None
    if options.enabled:
        funnel = await build_funnel_stats(
            raw_repo, window_hours=24, selected_count=len(stories), since_ms=ref_ms - 24 * 3_600_000)
        photos_by_code: dict[str, dict[str, Any]] = {}
        if (
            options.images and options.max_photos > 0 and llm_client is not None
            and callable(getattr(markdown_archive, "write_html", None))
        ):
            deep_only = [s for s in stories if str(s.get("tier") or "deep") != "brief"]
            photos_by_code = await curate_evening_photos(
                llm_client=llm_client, stories=deep_only, entries_by_id=resolved_entries,
                enriched_by_code=enriched_by_code or {}, target_date=target_date,
                max_photos=options.max_photos, concurrency=concurrency)
        chunks, html_path = await render_evening_issue(
            run_key=run_key, target_date=target_date, stories=stories,
            entries_by_id=resolved_entries, funnel_stats=funnel, options=options, archive=markdown_archive, fallback_chunks=full_chunks,
            photos_by_code=photos_by_code, llm_client=llm_client, concurrency=concurrency, phase_deadline_mono=phase_deadline_mono)
    if story_repo is not None:
        await story_repo.replace_run_stories(run_key, target_date, "evening", stories)
    cited_ids = list(dict.fromkeys(int(i) for story in stories for i in story["entry_ids"]))
    published = [int(resolved_entries[i].get("published_at_ms") or ref_ms) for i in cited_ids if i in resolved_entries]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=min(published) if published else ref_ms,
        window_end_ms=max(published) if published else ref_ms, entry_ids=list(dict.fromkeys([*cited_ids, *also_used])),
        digest_markdown=full_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=True,
        html_archive_path=str(html_path) if html_path is not None else None)
    result: dict[str, Any] = {"status": "synthesized", "uk_date": run_key, "entry_count": len(cited_ids),
                              "digest_markdown": full_md, "archive_path": str(archive_path),
                              "telegram_chunks": chunks, "sent_chunks": 0, "enrichment_stats": enrichment_stats}
    if html_path is not None:
        result["html_archive_path"] = str(html_path)
        result["telegram_doc_sent"] = 0
    return result

async def _empty_digest_result(
    *, run_key: str, target_date: str, window_start_ms: int, ref_ms: int, digest_min_score: int,
    digest_repo: Any, markdown_archive: Any, reason: str = "", candidates: int = 0) -> dict[str, Any]:
    explanation = f"{reason}\n\n看过 {candidates} 条候选，没有选用。" if reason else (
        f"今日暂无达到阈值（score >= {digest_min_score}）的新高信号条目。")
    quiet_md = f"# Intel Hub Evening Deep Digest — {run_key} ({issue_time('evening')})\n\n{explanation}\n"
    archive_path = markdown_archive.write_daily(run_key, quiet_md)
    chunks = [f"<b>Intel Hub 晚报 ({_esc(target_date)})</b>\n{_esc(explanation) if reason else '今日暂无高信号条目。'}"]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=window_start_ms, window_end_ms=ref_ms,
        entry_ids=[], digest_markdown=quiet_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=True)
    return {"status": "empty", "uk_date": run_key, "entry_count": 0, "digest_markdown": quiet_md,
            "archive_path": str(archive_path), "telegram_chunks": chunks, "sent_chunks": 0}

async def _load_local_entries(
    intel_repo: Any, selected: list[EveningStoryPlanItem], entries_by_id: dict[int, dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    ids = list(dict.fromkeys(int(i) for item in selected for i in item.entry_ids))
    fetch, hydrated = getattr(intel_repo, "get_entries_with_raw", None), dict(entries_by_id)
    if fetch is None or not ids:
        return hydrated
    try:
        for row in await fetch(ids):
            hydrated[int(row["id"])] = {**hydrated.get(int(row["id"]), {}), **row}
    except Exception as exc:  # raw hydration is best-effort; summaries still render
        logger.warning("get_entries_with_raw failed; using hydrated summaries: %s", type(exc).__name__)
    return hydrated

def _log_repetition_stats(stats: dict[str, Any]) -> None:
    logger.info(
        "repetition run_key=%s planned=%d skipped=%d follow_up=%d major_turn=%d "
        "stale_dropped=%d in_run_merged=%d planner_fallback=%s",
        stats.get("run_key"), int(stats.get("planned") or 0), int(stats.get("skipped") or 0),
        int(stats.get("follow_up") or 0), int(stats.get("major_turn") or 0),
        int(stats.get("stale_dropped") or 0), int(stats.get("in_run_merged") or 0),
        str(bool(stats.get("planner_fallback"))).lower())


def _repetition_stats(
    run_key: str, items: list[EveningStoryPlanItem], stale_dropped: int, in_run_merged: int,
) -> dict[str, Any]:
    return {
        "run_key": run_key,
        "planned": len(items),
        "follow_up": sum(1 for item in items if str(item.follow_up_of or "").strip()),
        "major_turn": sum(1 for item in items if bool(item.major_turn)),
        "stale_dropped": stale_dropped,
        "in_run_merged": in_run_merged,
    }

async def _select_plan(
    llm_client: LLMClient, target_date: str, by_topic: dict[str, list[dict[str, Any]]],
    morning_stories: list[dict[str, Any]], *, min_per_topic: int, max_per_topic: int, max_total: int, ref_ms: int,
    deep_max_per_topic: int | None = None, brief_max_per_topic: int | None = None,
    deep_max_total: int | None = None, exclude_ids: Any = (),
    yesterday_memory: list[dict[str, Any]] | None = None, yesterday_cutoff_ms: int | None = None,
    run_key: str = "",
) -> tuple[list[EveningStoryPlanItem], dict[str, Any]]:
    brief_max = brief_max_per_topic if brief_max_per_topic is not None else max_per_topic
    memory = list(yesterday_memory or [])
    sys_p, usr_p = build_evening_selection_prompts(
        uk_date=target_date, by_topic=by_topic, morning_stories=morning_stories,
        min_per_topic=min_per_topic, max_per_topic=max_per_topic, max_total=max_total, now_ms=ref_ms,
        yesterday_stories=memory, brief_max_per_topic=brief_max)
    try:
        plan = await llm_client.complete_json(
            stage="digest_select", system_prompt=sys_p, user_prompt=usr_p,
            schema_cls=EveningSelectionPlan, max_tokens=20480)
        # rule_only is code-only (selection fallback); never trust it from LLM JSON.
        raw_items = [item.model_copy(update={"rule_only": False}) for item in plan.stories]
        if not raw_items and plan.quiet_reason.strip() and min_per_topic <= 0:
            return [], {**_repetition_stats(run_key, [], 0, 0), "quiet_reason": plan.quiet_reason.strip()}
        if not raw_items:
            logger.warning("Evening selection plan empty/invalid; using deterministic fallback")
            raw_items = _fallback_plan(by_topic, min_per_topic)
    except _LLM_FAILURES as exc:
        logger.warning("Evening selection fallback (%s): %s", type(exc).__name__, exc)
        raw_items = _fallback_plan(by_topic, min_per_topic)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    missed = overlooked(by_topic, [item.entry_ids for item in raw_items])
    raw_items = [*(_deterministic_item(str(row["topic"]), row) for row in missed), *raw_items]
    raw_items = [
        item.model_copy(update={"tier": "brief"})
        if is_muted(entries_by_id[i] for i in item.entry_ids if i in entries_by_id) else item for item in raw_items]
    raw_items, merged_exclude, stale_dropped = filter_repeats(
        raw_items, memory, entries_by_id, cutoff_ms=yesterday_cutoff_ms,
        exclude_ids=exclude_ids, run_key=run_key)
    raw_items = validate_follow_ups(raw_items, memory, run_key=run_key)
    normalized = normalize_plan(
        raw_items, by_topic, entries_by_id=entries_by_id, min_per_topic=min_per_topic,
        deep_max_per_topic=deep_max_per_topic if deep_max_per_topic is not None else max_per_topic,
        brief_max_per_topic=brief_max,
        deep_max_total=deep_max_total if deep_max_total is not None else max_total,
        max_total=max_total, exclude_ids=merged_exclude)
    selected, merged_headlines = dedupe_in_run(normalized, entries_by_id, run_key=run_key)
    selected = [
        continue_storyline(item, memory, entries_by_id).model_copy(
            update={"entry_ids": with_related(item.entry_ids, entries_by_id)}) for item in selected]
    return selected, _repetition_stats(run_key, selected, len(stale_dropped), len(merged_headlines))

def _build_stories(
    selected: list[EveningStoryPlanItem], dossiers: list[dict[str, Any]],
    resolved_entries: dict[int, dict[str, Any]], enriched: dict[int, dict[str, list[dict[str, Any]]]],
    enrichment_stats: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    per_story = (enrichment_stats or {}).get("per_story") or {}
    stories: list[dict[str, Any]] = []
    for idx, (item, fields) in enumerate(zip(selected, dossiers), start=1):
        local = [resolved_entries[i] for i in item.entry_ids if i in resolved_entries]
        links = _story_links(local, enriched.get(idx - 1) or {})
        stories.append({
            "story_code": f"E{idx}", "topic": item.topic, "tier": "deep", "headline": str(fields["headline"])[:160],
            "facts_text": str(fields["verified_facts"])[:2500],
            "perspectives_text": str(fields["perspectives"])[:2500],
            "community_text": str(fields["community_and_experts"])[:2000], "entry_ids": item.entry_ids,
            "storyline_key": str(item.storyline_key or fields.get("storyline_key") or "")[:80],
            "upgraded_from_morning": bool(item.upgraded_from_morning),
            "is_github_spotlight": bool(item.is_github_spotlight),
            "follow_up_of": str(item.follow_up_of or ""),
            "major_turn": bool(item.major_turn),
            "visual_blocks": fields.get("visual_blocks") or {},
            "web_sources": [{"label": label, "url": url} for label, url in links], "links": links,
            "fact_query": item.fact_query, "community_query": item.community_query,
            "expert_query": item.expert_query,
            "enrichment_stats": {**(per_story.get(idx - 1) or {}), "dossier_fallback": bool(fields.get("degraded"))}})
    return stories

def _split_and_code(
    deep_stories: list[dict[str, Any]], brief_stories: list[dict[str, Any]],
    deep_enriched: dict[int, dict[str, list[dict[str, Any]]]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, list[dict[str, Any]]]]]:
    """Capture enriched buckets by provisional code, merge per topic (deep first), renumber E1..En."""
    enriched_pre = {s["story_code"]: deep_enriched.get(i) or {} for i, s in enumerate(deep_stories)}
    bucket_by_id = {id(s): enriched_pre[s["story_code"]] for s in deep_stories}
    merged = sorted(
        deep_stories + brief_stories,
        key=lambda s: (ACTIVE_TOPICS.index(s["topic"]), s.get("tier") == "brief",
                       is_ordinary_follow_up(s)))
    for idx, story in enumerate(merged, start=1):
        story["story_code"] = f"E{idx}"
    enriched_by_code = {s["story_code"]: bucket_by_id[id(s)] for s in deep_stories}
    return merged, enriched_by_code


async def _review_stories(
    stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
    enriched_by_code: dict[str, dict[str, list[dict[str, Any]]]], earlier: list[dict[str, Any]],
) -> None:
    """Check every story against its sources and the earlier reports it builds on."""
    for story in stories:
        stats = story.get("enrichment_stats") or {}
        context = [
            str(row.get("facts_text") or "") for row in earlier
            if row.get("ref") == story.get("follow_up_of") or set(row.get("entry_ids") or []) & set(story["entry_ids"])
            or (story.get("storyline_key") and row.get("storyline_key") == story["storyline_key"])]
        await review_story(
            story, keys=("facts_text", "perspectives_text", "community_text"), entries_by_id=entries_by_id,
            web=enriched_by_code.get(story["story_code"]), context=context,
            degraded=bool(stats.get("dossier_fallback") or stats.get("brief_fallback")))


async def _produce_evening_stories(
    *, llm_client: LLMClient, target_date: str, selected: list[EveningStoryPlanItem],
    resolved_entries: dict[int, dict[str, Any]], web_search: Any | None, tavily_budget: int,
    concurrency: int, on_progress: Callable[[], None] | None,
    morning_stories: list[dict[str, Any]], ref_ms: int, draft: IssueDraft,
    story_repo: Any | None = None, yesterday_memory: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, list[dict[str, Any]]]], dict[str, Any]]:
    """Deep path (enrich + dossiers) first, then briefs serially; only deep carries enrichment."""
    deep_items = [i for i in selected if str(getattr(i, "tier", "deep") or "deep") != "brief"]
    brief_items = [i for i in selected if str(getattr(i, "tier", "deep") or "deep") == "brief"]
    web = draft.part("web")
    if web is None:
        enriched, enrichment_stats = await enrich_evening_stories(
            web_search=web_search, plan_items=deep_items, max_total_calls=tavily_budget,
            concurrency=concurrency, on_progress=on_progress)
        await draft.save("web", [enriched, enrichment_stats])
    else:
        enriched = {int(index): buckets for index, buckets in web[0].items()}
        per_story = {int(index): stats for index, stats in (web[1].get("per_story") or {}).items()}
        enrichment_stats = {**web[1], "per_story": per_story}
    dossiers = await _run_dossiers(
        llm_client=llm_client, target_date=target_date, items=deep_items, entries_by_id=resolved_entries,
        enriched_by_index=enriched, morning_stories=morning_stories, concurrency=concurrency,
        on_progress=on_progress, ref_ms=ref_ms, story_repo=story_repo, yesterday_memory=yesterday_memory,
        draft=draft)
    if len(dossiers) != len(deep_items):
        raise RuntimeError(f"Evening dossier count mismatch: {len(dossiers)}/{len(deep_items)}")
    deep_stories = _build_stories(deep_items, dossiers, resolved_entries, enriched, enrichment_stats)
    brief_stories = await run_briefs(
        llm_client=llm_client, target_date=target_date, items=brief_items,
        entries_by_id=resolved_entries, concurrency=concurrency,
        on_progress=on_progress, ref_ms=ref_ms, draft=draft)
    brief_fallbacks = [bool((s.get("enrichment_stats") or {}).get("brief_fallback")) for s in brief_stories]
    enrichment_stats = {**enrichment_stats, "brief_total": len(brief_stories),
                        "brief_fallback_total": sum(brief_fallbacks)}
    stories, enriched_by_code = _split_and_code(deep_stories, brief_stories, enriched)
    await _review_stories(stories, resolved_entries, enriched_by_code, [*morning_stories, *(yesterday_memory or [])])
    return stories, enriched_by_code, enrichment_stats


def _drafted_plan(draft: IssueDraft) -> tuple[list[EveningStoryPlanItem], dict[str, Any]] | None:
    plan = draft.part("plan")
    return ([EveningStoryPlanItem.model_validate(item) for item in plan[0]], plan[1]) if plan else None


async def _save_plan(
    draft: IssueDraft, selected: list[EveningStoryPlanItem], stats: dict[str, Any], notes: dict[str, Any],
) -> None:
    if not any(item.rule_only for item in selected):
        await draft.save("plan", [[item.model_dump() for item in selected], stats, *([notes] if notes else [])])


async def _choose_plan(
    llm_client: LLMClient, *, draft: IssueDraft, ranking: RankingConfig | None,
    desk_pool: dict[str, list[dict[str, Any]]], by_topic: dict[str, list[dict[str, Any]]],
    memory: list[dict[str, Any]], story_repo: Any | None, digest_repo: Any, target_date: str, ref_ms: int,
    morning_stories: list[dict[str, Any]], run_key: str, **limits: Any,
) -> tuple[list[EveningStoryPlanItem], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Return (plan, repetition stats, desk notes, reported memory): drafted, from the desk, or the old way."""
    if drafted := _drafted_plan(draft):
        saved = draft.part("plan")
        return (*drafted, saved[2] if len(saved) > 2 else {}, memory)
    cutoff_ms = await previous_pm_cutoff_ms(memory, digest_repo, target_date)
    if ranking is not None:
        desk = await select_with_desk(
            llm_client, ranking, desk_pool, morning_stories=morning_stories, memory=memory, cutoff_ms=cutoff_ms,
            target_date=target_date, ref_ms=ref_ms)
        if desk is not None:
            stats = _repetition_stats(run_key, desk.items, desk.skipped, desk.merged)
            if not desk.items and not desk.skipped:
                stats["quiet_reason"] = "今天没有达到上榜分数线的新内容。"
            return desk.items, stats, desk.notes, memory
        logger.warning("Editor desk unavailable; using the old selection path")
        memory = await load_reported_memory(story_repo, target_date, by_topic)
        cutoff_ms = await previous_pm_cutoff_ms(memory, digest_repo, target_date)
    selected, stats = await _select_plan(
        llm_client, target_date, by_topic, morning_stories, ref_ms=ref_ms, run_key=run_key,
        yesterday_memory=memory, yesterday_cutoff_ms=cutoff_ms, **limits)
    return selected, stats, {}, memory


def _attach_desk(stories: list[dict[str, Any]], notes: dict[str, Any]) -> list[int]:
    """Keep each story's desk rating and return every report its event covered."""
    members: list[int] = []
    for story in stories:
        if note := notes.get(str(story["entry_ids"][0])):
            story["enrichment_stats"] = {**(story.get("enrichment_stats") or {}), "desk": note["desk"]}
            members.extend(note["members"])
    return members


async def _already_saved(digest_repo: Any, run_key: str, target_date: str) -> dict[str, Any] | None:
    """Return an issue written earlier, so that only its delivery is left to do."""
    existing = await digest_repo.get_digest(run_key)
    resumed = _resume_existing_digest(existing, run_key)
    if resumed is None and existing is None:
        resumed = await _legacy_pm_resume(digest_repo, target_date)
    return None if resumed is None else {**resumed, "repetition_stats": _repetition_stats(run_key, [], 0, 0)}


async def run_daily_digest(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, markdown_archive: Any,
    story_repo: Any | None = None, web_search: Any | None = None, digest_min_score: int = 6,
    uk_date: str | None = None, now_ms: int | None = None, tavily_budget: int = 44,
    min_per_topic: int = 0, max_per_topic: int = 3, max_total_stories: int = 12,
    concurrency: int = 3, on_progress: Callable[[], None] | None = None,
    candidate_pool_per_topic: int = 40, exclude_source_ids: tuple[str, ...] = (),
    options: HtmlOptions = DEFAULT_HTML_OPTIONS, raw_repo: Any | None = None, deep_max_per_topic: int | None = None,
    brief_max_per_topic: int | None = None, deep_max_total: int | None = None, exclude_entry_ids: Any = (),
    source_soft_cap: int | None = None, candidate_max_age_hours: int = 72,
    phase_deadline_mono: float | None = None, state_repo: StateRepo | None = None, ranking: RankingConfig | None = None,
) -> dict[str, Any]:
    """Run the Evening Deep Digest with crash-safe 2-phase commit."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    run_key, target_date = _normalize_run_key(uk_date, ref_ms, "-pm")
    if (resumed := await _already_saved(digest_repo, run_key, target_date)) is not None:
        return resumed
    by_topic = await _load_candidate_pool(
        intel_repo, digest_min_score=digest_min_score, pool_per_topic=candidate_pool_per_topic,
        exclude_source_ids=exclude_source_ids, source_soft_cap=source_soft_cap, candidate_max_age_hours=candidate_max_age_hours)
    desk_pool = await load_desk_pool(
        intel_repo, digest_min_score=digest_min_score, exclude_source_ids=exclude_source_ids,
        candidate_max_age_hours=candidate_max_age_hours, exclude_ids=exclude_entry_ids) if ranking else {}
    entries_by_id = {int(row["id"]): row for pool in (by_topic, desk_pool) for rows in pool.values() for row in rows}
    save_empty = partial(
        _empty_digest_result, run_key=run_key, target_date=target_date, window_start_ms=ref_ms - 24 * 3_600_000,
        ref_ms=ref_ms, digest_min_score=digest_min_score, digest_repo=digest_repo, markdown_archive=markdown_archive)
    if not entries_by_id:
        _log_repetition_stats(repetition_stats := _repetition_stats(run_key, [], 0, 0))
        return {**await save_empty(), "repetition_stats": repetition_stats}
    morning_stories = await story_repo.list_stories_for_run(f"{target_date}-am") if story_repo is not None else []
    memory = await load_reported_memory(story_repo, target_date, desk_pool or by_topic)
    await (draft := IssueDraft(state_repo, run_key)).load(ref_ms)
    selected, repetition_stats, notes, yesterday_memory = await _choose_plan(
        llm_client, draft=draft, ranking=ranking, desk_pool=desk_pool, by_topic=by_topic, memory=memory,
        story_repo=story_repo, digest_repo=digest_repo, target_date=target_date, ref_ms=ref_ms, run_key=run_key,
        morning_stories=morning_stories, min_per_topic=min_per_topic, max_per_topic=max_per_topic,
        max_total=max_total_stories, deep_max_per_topic=deep_max_per_topic, deep_max_total=deep_max_total,
        brief_max_per_topic=brief_max_per_topic, exclude_ids=exclude_entry_ids)
    _log_repetition_stats(repetition_stats)
    if not selected:
        quiet = await save_empty(
            reason=repetition_stats.get("quiet_reason") or "候选内容此前都已报道，没有新的进展。",
            candidates=len(entries_by_id))
        return {**quiet, "repetition_stats": repetition_stats}
    await _save_plan(draft, selected, repetition_stats, notes)
    _safe_progress(on_progress)
    resolved_entries = await _load_local_entries(intel_repo, selected, entries_by_id)
    stories, enriched_by_code, enrichment_stats = await _produce_evening_stories(
        llm_client=llm_client, target_date=target_date, selected=selected, resolved_entries=resolved_entries,
        web_search=web_search, tavily_budget=tavily_budget, concurrency=concurrency, on_progress=on_progress,
        morning_stories=morning_stories, ref_ms=ref_ms, draft=draft, story_repo=story_repo,
        yesterday_memory=yesterday_memory)
    result = await _finalize_evening(
        run_key=run_key, target_date=target_date, ref_ms=ref_ms, stories=stories, resolved_entries=resolved_entries,
        story_repo=story_repo, digest_repo=digest_repo, markdown_archive=markdown_archive, enrichment_stats=enrichment_stats,
        options=options, llm_client=llm_client, concurrency=concurrency, enriched_by_code=enriched_by_code,
        raw_repo=raw_repo, phase_deadline_mono=phase_deadline_mono, notes=notes)
    await draft.clear()
    return {**result, "repetition_stats": repetition_stats}

