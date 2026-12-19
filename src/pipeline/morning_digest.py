"""Stage 3A 07:15 UK Morning Brief synthesis, story persistence, and Telegram rendering (L4)."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.common.schemas import ACTIVE_TOPICS, MorningSectionSummary
from src.common.story_match import previous_issue_key
from src.common.time_utils import now_utc_ms
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.pipeline.briefing_prompts import build_morning_topic_prompts
from src.pipeline.briefing_html import build_funnel_stats, render_morning_issue
from src.pipeline.digest_synthesizer import (
    TOPIC_LABELS, _normalize_run_key, _resume_existing_digest,
    format_html_link, safe_http_url, split_telegram_html,
)
from src.pipeline.evening_briefs import _safe_progress, _truncate_sentence
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.morning_plan import build_morning_plan, is_ordinary_follow_up
from src.pipeline.story_enricher import verify_morning_headlines

logger = logging.getLogger(__name__)
_TRANSIENT_FAILURES = (QuotaExceededError, RateLimitCooldownError, TransientLLMError)
_REF_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(am|pm):(.+)$")
_FOLLOW_UP_LIMIT_CHARS = 120
_EMPTY_TOPIC_TEXT = "暂无隔夜新增"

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

def _by_active_topic(by_topic: dict[str, list[dict[str, Any]]] | None) -> dict[str, list[dict[str, Any]]]:
    data = by_topic or {}
    return {topic: list(data.get(topic) or []) for topic in ACTIVE_TOPICS}

def _external_format_helper(name: str) -> Any | None:
    try:
        from src.pipeline import briefing_html
    except ImportError as exc:
        logger.debug("briefing_html unavailable for %s: %s", name, type(exc).__name__)
        return None
    helper = getattr(briefing_html, name, None)
    return helper if callable(helper) else None

def _local_format_prior_label(ref: str) -> str:
    text = str(ref or "").strip()
    match = _REF_RE.match(text)
    if not match:
        return text
    _year, month, day, suffix, code = match.groups()
    return f"{month}-{day} {'早' if suffix == 'am' else '晚'} {code}"

def _local_format_follow_up_line(story: dict[str, Any], *, html: bool) -> str:
    code = str(story.get("story_code") or "").strip()
    increment = " ".join(str(story.get("facts_text") or story.get("brief") or "").split())
    prior = _local_format_prior_label(str(story.get("follow_up_of") or ""))
    if html:
        return f"↻ 跟进 <code>[{_esc(code)}]</code> {_esc(increment)} · 前情 {_esc(prior)}"
    return f"↻ 跟进 [{code}] {increment} · 前情 {prior}"

def format_prior_label(ref: str) -> str:
    """Render a memory ref like 2026-12-18-pm:E6 as 12-18 晚 E6 (shared contract)."""
    helper = _external_format_helper("format_prior_label")
    return str(helper(ref)) if helper is not None else _local_format_prior_label(ref)

def format_follow_up_line(story: dict[str, Any], *, html: bool) -> str:
    """Render one ordinary follow-up as a single line (shared contract with HTML layer)."""
    helper = _external_format_helper("format_follow_up_line")
    if helper is not None:
        return str(helper(story, html=html))
    return _local_format_follow_up_line(story, html=html)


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

def _source_links(
    item: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]
) -> list[str]:
    """Return up to 3 distinct HTML links for a merged story, labelling HN/Reddit."""
    rows: list[tuple[dict[str, Any], str]] = []
    seen: set[str] = set()
    for entry_id in item["entry_ids"][:3]:
        row = entries_by_id.get(entry_id) or {}
        url = safe_http_url(row.get("url"))
        if url and url not in seen:
            seen.add(url)
            rows.append((row, url))
    links: list[str] = []
    for index, (row, url) in enumerate(rows, start=1):
        source_type = str(row.get("source_type") or "").lower()
        if source_type == "hn":
            label = "HN"
        elif source_type == "reddit":
            label = "Reddit"
        else:
            label = f"来源{index}" if len(rows) > 1 else "来源"
        links.append(format_html_link(label, url))
    return links

def _major_turn_suffix(item: dict[str, Any], *, html_mode: bool) -> str:
    suffix = " · 跟进 · 重大进展"
    prior_ref = str(item.get("follow_up_of") or "").strip()
    if prior_ref:
        prior = format_prior_label(prior_ref)
        if html_mode:
            prior = str(html.escape(prior, quote=True))
        suffix += f" · 前情 {prior}"
    if html_mode:
        return suffix.replace("跟进 · 重大进展", "<i>跟进 · 重大进展</i>")
    return suffix

def _render_chunk_item(item: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]) -> str:
    code = _esc(item["story_code"])
    suffix = _major_turn_suffix(item, html_mode=True) if item.get("major_turn") else ""
    lines = [f"• <code>[{code}]</code> <b>{_esc(item['headline'])}</b>{suffix}",
             _esc(item["brief"])]
    links = _source_links(item, entries_by_id)
    if links:
        lines.append(f"🔗 {code}: " + " / ".join(links))
    return "\n".join(lines)

def _render_chunks(
    target_date: str, sections: list[dict[str, Any]],
    entries_by_id: dict[int, dict[str, Any]], degraded_topics: list[str],
) -> list[str]:
    header = f"<b>早报速览 · {_esc(target_date)} (07:15 UK)</b>"
    if degraded_topics:
        labels = "、".join(_esc(TOPIC_LABELS.get(topic, topic)) for topic in degraded_topics)
        header += f"\n<i>⚠️ 以下板块为降级摘要：{labels}</i>"
    blocks: list[str] = []
    for section in sections:
        label = _esc(TOPIC_LABELS.get(section["topic"], section["topic"]))
        if not section["items"]:
            blocks.append(f"<b>【{label}】</b>\n{_EMPTY_TOPIC_TEXT}")
            continue
        overview = str(section.get("overview") or "").strip()
        blocks.append(f"<b>【{label}】</b>\n{_esc(overview)}" if overview else f"<b>【{label}】</b>")
        for item in section["items"]:
            if is_ordinary_follow_up(item):
                blocks.append("• " + format_follow_up_line(item, html=True))
            else:
                blocks.append(_render_chunk_item(item, entries_by_id))
    blocks.append("<i>💬 回复 /ask M1 可追问单条详情，晚间 20:00 对持续发酵事件做深度拆解</i>")
    return split_telegram_html(blocks, header=header, max_chars=3800)

def _story_rows(
    sections: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    stories: list[dict[str, Any]] = []
    for section in sections:
        for item in section["items"]:
            sources: list[dict[str, str]] = []
            for entry_id in item["entry_ids"][:3]:
                row = entries_by_id.get(entry_id) or {}
                url = safe_http_url(row.get("url"))
                if url and all(source["url"] != url for source in sources):
                    sources.append({"label": "来源", "url": url})
            stories.append({
                "story_code": item["story_code"],
                "topic": section["topic"],
                "headline": item["headline"][:160],
                "facts_text": item["brief"],
                "entry_ids": item["entry_ids"],
                "storyline_key": item.get("storyline_key") or "",
                "follow_up_of": item.get("follow_up_of") or "",
                "major_turn": bool(item.get("major_turn")),
                "web_sources": sources,
            })
    return stories

def _markdown_refs(item: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]) -> list[str]:
    refs: list[str] = []
    for entry_id in item["entry_ids"][:4]:
        row = entries_by_id.get(entry_id) or {}
        title = str(row.get("title_zh") or row.get("raw_title") or f"#{entry_id}")[:100]
        url = safe_http_url(row.get("url"))
        refs.append(f"[{title}]({url})" if url else title)
    return refs

def _render_markdown(
    run_key: str, sections: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]]
) -> str:
    lines = [f"# Intel Hub Morning Brief — {run_key} (07:15 UK)", ""]
    for section in sections:
        label = TOPIC_LABELS.get(section["topic"], section["topic"])
        lines.extend([f"## {label} (`{section['topic']}`)", ""])
        if not section["items"]:
            lines.extend([_EMPTY_TOPIC_TEXT, ""])
            continue
        if str(section.get("overview") or "").strip():
            lines.extend([f"**概览**: {section['overview']}", ""])
        for item in section["items"]:
            if is_ordinary_follow_up(item):
                lines.extend([f"- {format_follow_up_line(item, html=False)}", ""])
                continue
            heading = f"### [{item['story_code']}] {item['headline']}"
            if item.get("major_turn"):
                heading += _major_turn_suffix(item, html_mode=False)
            lines.extend([heading, f"- **要点**: {item['brief']}"])
            refs = _markdown_refs(item, entries_by_id)
            if refs:
                lines.append(f"- **来源**: {'; '.join(dict.fromkeys(refs))}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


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


async def _load_morning_memory(story_repo: Any, memory_keys: list[str]) -> list[dict[str, Any]]:
    builder = getattr(story_repo, "build_reported_memory", None)
    if not callable(builder):
        logger.warning("story_repo lacks build_reported_memory; morning memory disabled")
        return []
    try:
        memory = await builder(memory_keys)
    except Exception as exc:  # memory is best-effort; planner still gets candidates
        logger.warning("build_reported_memory failed (%s); morning memory disabled", type(exc).__name__)
        return []
    return [item for item in (memory or []) if isinstance(item, dict)]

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


async def _synthesize_sections(
    *, llm_client: LLMClient, target_date: str, run_key: str,
    plan_by_topic: dict[str, list[dict[str, Any]]],
    entries_by_id: dict[int, dict[str, Any]], web_context: list[dict[str, Any]],
    ref_ms: int, concurrency: int, on_progress: Callable[[], None] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    active = [(topic, plan_by_topic[topic]) for topic in ACTIVE_TOPICS if plan_by_topic.get(topic)]
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, dict[str, Any] | None] = {}
    failures: dict[str, BaseException] = {}

    async def run_one(topic: str, stories: list[dict[str, Any]]) -> None:
        async with semaphore:
            try:
                results[topic] = await _synthesize_topic(
                    llm_client=llm_client, target_date=target_date, topic=topic,
                    plan_stories=stories, entries_by_id=entries_by_id,
                    web_context=web_context, ref_ms=ref_ms,
                    on_progress=on_progress, run_key=run_key)
            except _TRANSIENT_FAILURES + (SchemaValidationError,) as exc:
                failures[topic] = exc
                logger.warning("Morning topic '%s' degraded (%s): %s", topic, type(exc).__name__, exc)

    async with asyncio.TaskGroup() as group:
        for topic, stories in active:
            group.create_task(run_one(topic, stories))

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
    window_hours: int = 16, html_briefing_enabled: bool = True, html_embed_fonts: bool = True,
    fonts_dir: Path | None = None, raw_repo: Any | None = None,
    llm_client: LLMClient | None = None, concurrency: int = 2,
    html_bilingual_enabled: bool = True, phase_deadline_mono: float | None = None,
) -> dict[str, Any]:
    _assign_codes(sections)
    stories = _story_rows(sections, entries_by_id)
    full_chunks = _render_chunks(target_date, sections, entries_by_id, degraded_topics)
    full_md = _render_markdown(run_key, sections, entries_by_id)
    archive_path = markdown_archive.write_daily(run_key, full_md)
    chunks, html_path = full_chunks, None
    if html_briefing_enabled:
        funnel = await build_funnel_stats(
            raw_repo, window_hours=window_hours, selected_count=len(stories), since_ms=window_start_ms)
        chunks, html_path = await render_morning_issue(
            run_key=run_key, target_date=target_date, sections=sections, stories=stories,
            entries_by_id=entries_by_id, funnel_stats=funnel, fonts_dir=fonts_dir,
            embed_fonts=html_embed_fonts, archive=markdown_archive,
            fallback_chunks=full_chunks, degraded_topics=degraded_topics,
            bilingual_enabled=html_bilingual_enabled, llm_client=llm_client,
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
    quiet_md = f"# Intel Hub Morning Brief — {run_key} (07:15 UK)\n\n过去 {window_hours} 小时暂无达到阈值（score >= {digest_min_score}）的高信号更新。\n"
    archive_path = markdown_archive.write_daily(run_key, quiet_md)
    chunks = [f"<b>早报速览 · {_esc(target_date)} (07:15 UK)</b>\n过去 {window_hours} 小时暂无高信号更新。"]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=window_start_ms, window_end_ms=ref_ms,
        entry_ids=[], digest_markdown=quiet_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=False)
    return {"status": "empty", "uk_date": run_key, "entry_count": 0, "digest_markdown": quiet_md,
            "archive_path": str(archive_path), "telegram_chunks": chunks, "sent_chunks": 0,
            "degraded_topics": []}


async def _fetch_morning_candidates(
    intel_repo: Any, *, window_start_ms: int, digest_min_score: int,
    exclude_source_ids: tuple[str, ...],
) -> dict[str, list[dict[str, Any]]]:
    fetch_kwargs: dict[str, Any] = {
        "since_ms": window_start_ms, "min_score": digest_min_score,
        "limit_per_topic": 12, "exclude_claimed": True,
    }
    if exclude_source_ids:
        fetch_kwargs["exclude_source_ids"] = exclude_source_ids
    return _by_active_topic(await intel_repo.fetch_recent_by_topic(**fetch_kwargs))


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


async def _prepare_plan(
    *, llm_client: LLMClient, run_key: str, target_date: str, intel_repo: Any,
    story_repo: Any, by_topic: dict[str, list[dict[str, Any]]],
    max_total_stories: int, ref_ms: int,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    by_topic = await _hydrate_by_topic(intel_repo, by_topic)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    memory_keys = [previous_issue_key(target_date, "pm"), previous_issue_key(target_date, "am")]
    memory = await _load_morning_memory(story_repo, memory_keys)
    outcome = await build_morning_plan(
        llm_client=llm_client, run_key=run_key, target_date=target_date,
        by_topic=by_topic, memory=memory, max_total_stories=max_total_stories, now_ms=ref_ms)
    return entries_by_id, outcome


async def run_morning_brief(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, story_repo: Any,
    markdown_archive: Any, web_search: Any | None = None, digest_min_score: int = 6,
    window_hours: int = 16, tavily_budget: int = 6, max_total_stories: int = 16,
    uk_date: str | None = None, now_ms: int | None = None, concurrency: int = 2,
    on_progress: Callable[[], None] | None = None,
    exclude_source_ids: tuple[str, ...] = (),
    html_briefing_enabled: bool = True, html_embed_fonts: bool = True,
    fonts_dir: Path | None = None, raw_repo: Any | None = None,
    html_bilingual_enabled: bool = True, phase_deadline_mono: float | None = None,
) -> dict[str, Any]:
    """Run the 07:15 UK Morning Brief without stamping intel_entries.digest_id."""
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
        exclude_source_ids=exclude_source_ids)
    if not any(by_topic.values()):
        stats = _finalize_stats(run_key, {"stats": {}, "planner_fallback": False})
        _log_repetition_stats(stats)
        return await _empty_morning_with_meta(
            **empty_kwargs, planner_fallback=False, stats=stats)
    entries_by_id, outcome = await _prepare_plan(
        llm_client=llm_client, run_key=run_key, target_date=target_date,
        intel_repo=intel_repo, story_repo=story_repo, by_topic=by_topic,
        max_total_stories=max_total_stories, ref_ms=ref_ms)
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
        on_progress=on_progress)
    result = await _finalize_morning(
        run_key=run_key, target_date=target_date, sections=sections, entries_by_id=entries_by_id,
        window_start_ms=window_start_ms, ref_ms=ref_ms, story_repo=story_repo,
        digest_repo=digest_repo, markdown_archive=markdown_archive, degraded_topics=degraded_topics,
        window_hours=window_hours, html_briefing_enabled=html_briefing_enabled,
        html_embed_fonts=html_embed_fonts, fonts_dir=fonts_dir, raw_repo=raw_repo,
        llm_client=llm_client, concurrency=concurrency,
        html_bilingual_enabled=html_bilingual_enabled, phase_deadline_mono=phase_deadline_mono)
    return _attach_plan_meta(result, planner_fallback, stats)
