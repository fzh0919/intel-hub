"""Stage 3A Morning Brief synthesis, story persistence, and Telegram rendering (L4)."""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Callable
from typing import Any

from src.common.issue_clock import issue_time
from src.common.topics import ACTIVE_TOPICS
from src.common.time_utils import now_utc_ms
from src.config import RankingConfig
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.engine.event_pool import with_related
from src.pipeline.briefing_html import (
    build_funnel_stats, render_morning_issue,
)
from src.pipeline.digest_synthesizer import (
    _normalize_run_key, _resume_existing_digest,
)
from src.pipeline.briefing_packing import MORNING_POOL_PER_TOPIC
from src.pipeline.candidate_pool import FETCH_FACTOR, _by_active_topic, _cap_per_source
from src.pipeline.desk_flow import FETCH_PER_TOPIC
from src.pipeline.drafts import IssueDraft
from src.storage.db.state_repo import StateRepo
from src.pipeline.evidence import review_story, supported_text
from src.pipeline.html_options import DEFAULT_HTML_OPTIONS, HtmlOptions
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.morning_desk import attach_desk_stats, build_desk_outcome, desk_pool, old_pool, write_topic
from src.pipeline.morning_render import _render_chunks, _render_markdown, _story_rows
from src.pipeline.morning_plan import build_morning_plan
from src.pipeline.morning_writer import _degrade_topic_from_plan
from src.pipeline.story_enricher import verify_morning_headlines
from src.pipeline.story_repetition import continue_storyline, load_reported_memory

logger = logging.getLogger(__name__)
_TRANSIENT_FAILURES = (QuotaExceededError, RateLimitCooldownError, TransientLLMError)
def _esc(value: Any) -> str:
    return html.escape(str(value or "").strip(), quote=True)

def _finalize_stats(run_key: str, outcome: dict[str, Any]) -> dict[str, Any]:
    stats: dict[str, Any] = {"run_key": run_key, "planned": 0, "skipped": 0, "follow_up": 0,
                             "major_turn": 0, "dropped": 0, "stale_dropped": 0, "in_run_merged": 0,
                             "planner_fallback": bool(outcome.get("planner_fallback"))}
    stats.update(outcome.get("stats") or {})
    stats["run_key"] = run_key
    stats["planner_fallback"] = bool(outcome.get("planner_fallback"))
    return stats

def _log_repetition_stats(stats: dict[str, Any]) -> None:
    logger.info(
        "repetition run_key=%s planned=%d skipped=%d follow_up=%d major_turn=%d "
        "stale_dropped=%d in_run_merged=%d planner_fallback=%s",
        stats.get("run_key"), int(stats.get("planned") or 0), int(stats.get("skipped") or 0),
        int(stats.get("follow_up") or 0), int(stats.get("major_turn") or 0),
        int(stats.get("stale_dropped") or 0), int(stats.get("in_run_merged") or 0),
        str(bool(stats.get("planner_fallback"))).lower())

def _attach_plan_meta(result: dict[str, Any], planner_fallback: bool, stats: dict[str, Any]) -> dict[str, Any]:
    result["planner_fallback"] = bool(planner_fallback)
    result["repetition_stats"] = stats
    return result

async def _hydrate_by_topic(
    intel_repo: Any, by_topic: dict[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    """Best-effort full raw_text hydration; degrade to summary-only rows on failure."""
    fetch = getattr(intel_repo, "get_entries_with_raw", None)
    hydrated = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    if fetch is None or not hydrated:
        return by_topic
    try:
        for row in await fetch(list(hydrated)):
            entry_id = int(row["id"])
            hydrated[entry_id] = {**hydrated.get(entry_id, {}), **row}
    except Exception as exc:  # raw hydration is best-effort; summaries still render
        logger.warning("get_entries_with_raw failed; using summary-only rows: %s", type(exc).__name__)
        return by_topic
    return {
        topic: [hydrated.get(int(row["id"]), row) for row in rows]
        for topic, rows in by_topic.items()
    }

def _assign_codes(sections: list[dict[str, Any]]) -> int:
    counter = 0
    for section in sections:
        for item in section["items"]:
            counter += 1
            item["story_code"] = f"M{counter}"
    return counter


async def _morning_web_context(
    web_search: Any | None, top_entries: list[dict[str, Any]], tavily_budget: int
) -> list[dict[str, Any]]:
    try:
        verified = await verify_morning_headlines(
            web_search=web_search, top_entries=top_entries, max_calls=tavily_budget)
        return [row for item in verified for row in (item.get("results") or [])]
    except Exception as exc:  # verification is optional; the brief must still ship
        logger.warning("Morning headline verification failed: %s", type(exc).__name__)
        return []


async def _synthesize_sections(
    *, llm_client: LLMClient, target_date: str, run_key: str,
    plan_by_topic: dict[str, list[dict[str, Any]]],
    entries_by_id: dict[int, dict[str, Any]], web_context: list[dict[str, Any]],
    ref_ms: int, concurrency: int, on_progress: Callable[[], None] | None, draft: IssueDraft,
) -> tuple[list[dict[str, Any]], list[str]]:
    active = [(topic, plan_by_topic[topic]) for topic in ACTIVE_TOPICS if plan_by_topic.get(topic)]
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, dict[str, Any] | None] = {}
    failures: dict[str, BaseException] = {}

    async def run_one(topic: str, stories: list[dict[str, Any]]) -> None:
        async with semaphore:
            results[topic] = draft.part(f"section:{topic}")
            if results[topic] is not None:
                return
            try:
                results[topic] = await write_topic(
                    llm_client=llm_client, target_date=target_date, topic=topic,
                    plan_stories=stories, entries_by_id=entries_by_id,
                    web_context=web_context, ref_ms=ref_ms,
                    on_progress=on_progress, run_key=run_key)
                await draft.save(f"section:{topic}", results[topic])
            except _TRANSIENT_FAILURES + (SchemaValidationError,) as exc:
                failures[topic] = exc
                logger.warning("Morning topic '%s' degraded (%s): %s", topic, type(exc).__name__, exc)

    async with asyncio.TaskGroup() as group:
        for topic, stories in active:
            group.create_task(run_one(topic, stories))

    # Total transient outage: raise so the scheduler backs off and retries instead of
    # shipping a fully degraded brief. Partial failures still degrade from the plan.
    transient = [exc for exc in failures.values() if isinstance(exc, _TRANSIENT_FAILURES)]
    succeeded = sum(1 for topic, _ in active if results.get(topic) is not None)
    if active and succeeded == 0 and transient:
        raise transient[-1]

    sections: list[dict[str, Any]] = []
    degraded: list[str] = []
    for topic in ACTIVE_TOPICS:
        stories = plan_by_topic.get(topic) or []
        if not stories:
            sections.append({"topic": topic, "overview": "", "items": []})
        elif topic in failures:
            sections.append(_degrade_topic_from_plan(
                topic=topic, plan_stories=stories, entries_by_id=entries_by_id))
            degraded.append(topic)
        else:
            sections.append(results[topic])  # type: ignore[arg-type]
    attach_desk_stats(sections, plan_by_topic)
    return sections, degraded

def _planned_entries(
    plan_by_topic: dict[str, list[dict[str, Any]]],
    entries_by_id: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    ids = [
        entry_id for topic in ACTIVE_TOPICS
        for story in (plan_by_topic.get(topic) or [])
        for entry_id in story["entry_ids"]
    ]
    return [entries_by_id[entry_id] for entry_id in dict.fromkeys(ids) if entry_id in entries_by_id]

async def _finalize_morning(
    *, run_key: str, target_date: str, sections: list[dict[str, Any]],
    entries_by_id: dict[int, dict[str, Any]], window_start_ms: int, ref_ms: int,
    story_repo: Any, digest_repo: Any, markdown_archive: Any, degraded_topics: list[str],
    options: HtmlOptions, window_hours: int = 16, raw_repo: Any | None = None,
    llm_client: LLMClient | None = None, concurrency: int = 2, phase_deadline_mono: float | None = None,
) -> dict[str, Any]:
    _assign_codes(sections)
    stories = _story_rows(sections, entries_by_id)
    full_chunks = _render_chunks(target_date, sections, entries_by_id, degraded_topics)
    full_md = _render_markdown(run_key, sections, entries_by_id)
    archive_path = markdown_archive.write_daily(run_key, full_md)
    chunks, html_path = full_chunks, None
    if options.enabled:
        funnel = await build_funnel_stats(
            raw_repo, window_hours=window_hours, selected_count=len(stories), since_ms=window_start_ms)
        chunks, html_path = await render_morning_issue(
            run_key=run_key, target_date=target_date, sections=sections, stories=stories,
            entries_by_id=entries_by_id, funnel_stats=funnel, options=options, archive=markdown_archive,
            fallback_chunks=full_chunks, degraded_topics=degraded_topics,
            llm_client=llm_client,
            concurrency=concurrency, phase_deadline_mono=phase_deadline_mono)
    if stories:
        await story_repo.replace_run_stories(run_key, target_date, "morning", stories)
    cited_ids = list(dict.fromkeys(int(i) for story in stories for i in story["entry_ids"]))
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=window_start_ms, window_end_ms=ref_ms,
        entry_ids=cited_ids, digest_markdown=full_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=False,
        html_archive_path=str(html_path) if html_path is not None else None)
    result: dict[str, Any] = {"status": "synthesized", "uk_date": run_key, "entry_count": len(cited_ids),
                              "digest_markdown": full_md, "archive_path": str(archive_path),
                              "telegram_chunks": chunks, "sent_chunks": 0, "degraded_topics": degraded_topics}
    if html_path is not None:
        result["html_archive_path"] = str(html_path)
        result["telegram_doc_sent"] = 0
    return result


async def _empty_morning_result(
    *, run_key: str, target_date: str, window_start_ms: int, ref_ms: int,
    digest_min_score: int, window_hours: int, digest_repo: Any, markdown_archive: Any,
) -> dict[str, Any]:
    quiet_md = f"# Intel Hub Morning Brief — {run_key} ({issue_time('morning')})\n\n过去 {window_hours} 小时暂无达到阈值（score >= {digest_min_score}）的高信号更新。\n"
    archive_path = markdown_archive.write_daily(run_key, quiet_md)
    chunks = [f"<b>早报速览 · {_esc(target_date)} ({issue_time('morning')})</b>\n过去 {window_hours} 小时暂无高信号更新。"]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=window_start_ms, window_end_ms=ref_ms,
        entry_ids=[], digest_markdown=quiet_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=False)
    return {"status": "empty", "uk_date": run_key, "entry_count": 0, "digest_markdown": quiet_md,
            "archive_path": str(archive_path), "telegram_chunks": chunks, "sent_chunks": 0,
            "degraded_topics": []}


async def _fetch_morning_candidates(
    intel_repo: Any, *, window_start_ms: int, digest_min_score: int,
    exclude_source_ids: tuple[str, ...], source_soft_cap: int | None = None, desk: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    fetch_kwargs: dict[str, Any] = {
        "since_ms": window_start_ms, "min_score": digest_min_score,
        # More than the pool, so other sources can take the places a busy one gives up.
        "limit_per_topic": FETCH_PER_TOPIC if desk else MORNING_POOL_PER_TOPIC * FETCH_FACTOR, "exclude_claimed": True,
    }
    if exclude_source_ids:
        fetch_kwargs["exclude_source_ids"] = exclude_source_ids
    by_topic = _by_active_topic(await intel_repo.fetch_recent_by_topic(**fetch_kwargs))
    if desk:  # the desk trims by age and score itself, without a per-source cap
        return by_topic
    return {topic: _cap_per_source(rows, source_soft_cap, MORNING_POOL_PER_TOPIC) for topic, rows in by_topic.items()}


async def _empty_morning_with_meta(
    *, run_key: str, target_date: str, window_start_ms: int, ref_ms: int,
    digest_min_score: int, window_hours: int, digest_repo: Any, markdown_archive: Any,
    planner_fallback: bool, stats: dict[str, Any],
) -> dict[str, Any]:
    result = await _empty_morning_result(
        run_key=run_key, target_date=target_date, window_start_ms=window_start_ms,
        ref_ms=ref_ms, digest_min_score=digest_min_score, window_hours=window_hours,
        digest_repo=digest_repo, markdown_archive=markdown_archive)
    return _attach_plan_meta(result, planner_fallback, stats)


async def _planning_context(
    intel_repo: Any, story_repo: Any, by_topic: dict[str, list[dict[str, Any]]], target_date: str,
) -> tuple[dict[str, list[dict[str, Any]]], dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """Load the candidates in full and what earlier issues reported about them."""
    by_topic = await _hydrate_by_topic(intel_repo, by_topic)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    memory = await load_reported_memory(story_repo, target_date, by_topic, suffixes=("pm", "am"))
    return by_topic, entries_by_id, memory


async def _prepare_plan(
    *, draft: IssueDraft, llm_client: LLMClient, run_key: str, target_date: str, intel_repo: Any,
    story_repo: Any, by_topic: dict[str, list[dict[str, Any]]],
    max_total_stories: int, ref_ms: int, ranking: RankingConfig | None = None,
    source_soft_cap: int | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    pool, entries_by_id, memory = await _planning_context(
        intel_repo, story_repo, desk_pool(by_topic, ref_ms) if ranking else by_topic, target_date)
    outcome: dict[str, Any] | None = draft.part("plan")
    if outcome is not None:
        await _load_missing_entries(intel_repo, outcome, entries_by_id)
        return entries_by_id, outcome
    if ranking is not None:
        outcome = await build_desk_outcome(
            llm_client, pool, memory, ranking=ranking, run_key=run_key, target_date=target_date,
            max_total_stories=max_total_stories, now_ms=ref_ms)
        if outcome is None:
            logger.warning("Editor desk unavailable for %s; using the old morning planner", run_key)
            pool, entries_by_id, memory = await _planning_context(
                intel_repo, story_repo, old_pool(by_topic, source_soft_cap), target_date)
    if outcome is None:
        outcome = await build_morning_plan(
            llm_client=llm_client, run_key=run_key, target_date=target_date,
            by_topic=pool, memory=memory, max_total_stories=max_total_stories, now_ms=ref_ms)
    outcome["by_topic"] = {
        topic: [continue_storyline(story, memory, entries_by_id) for story in stories]
        for topic, stories in (outcome.get("by_topic") or {}).items()}
    outcome["memory_facts"] = {row.get("ref"): row.get("facts_text") for row in memory}
    for stories in outcome["by_topic"].values():
        for story in stories:
            story["entry_ids"] = with_related(story["entry_ids"], entries_by_id)
    await _load_missing_entries(intel_repo, outcome, entries_by_id)
    if not outcome.get("planner_fallback"):
        await draft.save("plan", outcome)
    return entries_by_id, outcome


async def _load_missing_entries(
    intel_repo: Any, outcome: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]
) -> None:
    """Load planned entries that are not among the candidates."""
    stories = [story for rows in (outcome.get("by_topic") or {}).values() for story in rows]
    missing = [entry_id for story in stories for entry_id in story["entry_ids"] if entry_id not in entries_by_id]
    if missing:
        entries_by_id.update({int(row["id"]): row for row in await intel_repo.get_entries_with_raw(missing)})


async def _review_sections(
    sections: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]], web_context: list[dict[str, Any]],
    memory_facts: dict[str, str], degraded_topics: list[str],
) -> None:
    """Check every story and overview against the sources."""
    for section in sections:
        for item in section["items"]:
            await review_story(
                item, keys=("brief",), entries_by_id=entries_by_id, web={"context": web_context},
                context=[str(memory_facts.get(item.get("follow_up_of") or "") or "")],
                degraded=section["topic"] in degraded_topics)
        # The overview repeats the stories, so their checked texts are its source.
        section["overview"] = supported_text(
            section["overview"], [f"{item['headline']} {item['brief']}" for item in section["items"]])


async def run_morning_brief(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, story_repo: Any,
    markdown_archive: Any, web_search: Any | None = None, digest_min_score: int = 6,
    window_hours: int = 16, tavily_budget: int = 6, max_total_stories: int = 16,
    uk_date: str | None = None, now_ms: int | None = None, concurrency: int = 2,
    on_progress: Callable[[], None] | None = None,
    exclude_source_ids: tuple[str, ...] = (), source_soft_cap: int | None = None,
    options: HtmlOptions = DEFAULT_HTML_OPTIONS, raw_repo: Any | None = None, phase_deadline_mono: float | None = None, state_repo: StateRepo | None = None, ranking: RankingConfig | None = None,
) -> dict[str, Any]:
    """Run the Morning Brief without stamping intel_entries.digest_id."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    run_key, target_date = _normalize_run_key(uk_date, ref_ms, "-am")
    resumed = _resume_existing_digest(await digest_repo.get_digest(run_key), run_key)
    if resumed is not None:
        return resumed
    window_start_ms = ref_ms - max(1, int(window_hours)) * 3_600_000
    empty_kwargs: dict[str, Any] = {
        "run_key": run_key, "target_date": target_date, "window_start_ms": window_start_ms,
        "ref_ms": ref_ms, "digest_min_score": digest_min_score, "window_hours": window_hours,
        "digest_repo": digest_repo, "markdown_archive": markdown_archive,
    }
    by_topic = await _fetch_morning_candidates(
        intel_repo, window_start_ms=window_start_ms, digest_min_score=digest_min_score,
        exclude_source_ids=exclude_source_ids, source_soft_cap=source_soft_cap, desk=ranking is not None)
    if not any(by_topic.values()):
        stats = _finalize_stats(run_key, {"stats": {}, "planner_fallback": False})
        _log_repetition_stats(stats)
        return await _empty_morning_with_meta(
            **empty_kwargs, planner_fallback=False, stats=stats)
    draft = IssueDraft(state_repo, run_key)
    await draft.load(ref_ms)
    entries_by_id, outcome = await _prepare_plan(
        draft=draft, llm_client=llm_client, run_key=run_key, target_date=target_date,
        intel_repo=intel_repo, story_repo=story_repo, by_topic=by_topic,
        max_total_stories=max_total_stories, ref_ms=ref_ms, ranking=ranking, source_soft_cap=source_soft_cap)
    planner_fallback = bool(outcome.get("planner_fallback"))
    stats = _finalize_stats(run_key, outcome)
    _log_repetition_stats(stats)
    plan_by_topic = outcome.get("by_topic") or {topic: [] for topic in ACTIVE_TOPICS}
    planned = _planned_entries(plan_by_topic, entries_by_id)
    if not planned:
        return await _empty_morning_with_meta(
            **empty_kwargs, planner_fallback=planner_fallback, stats=stats)
    top_entries = sorted(planned, key=lambda row: (
        -int(row.get("importance_score") or 0), -int(row.get("published_at_ms") or 0)))
    web_context = await _morning_web_context(web_search, top_entries, tavily_budget)
    sections, degraded_topics = await _synthesize_sections(
        llm_client=llm_client, target_date=target_date, run_key=run_key,
        plan_by_topic=plan_by_topic, entries_by_id=entries_by_id,
        web_context=web_context, ref_ms=ref_ms, concurrency=concurrency,
        on_progress=on_progress, draft=draft)
    await _review_sections(sections, entries_by_id, web_context, outcome["memory_facts"], degraded_topics)
    result = await _finalize_morning(
        run_key=run_key, target_date=target_date, sections=sections, entries_by_id=entries_by_id,
        window_start_ms=window_start_ms, ref_ms=ref_ms, story_repo=story_repo,
        digest_repo=digest_repo, markdown_archive=markdown_archive, degraded_topics=degraded_topics,
        window_hours=window_hours, options=options, raw_repo=raw_repo,
        llm_client=llm_client, concurrency=concurrency, phase_deadline_mono=phase_deadline_mono)
    await draft.clear()
    return _attach_plan_meta(result, planner_fallback, stats)
