"""Stage 3A 07:15 UK Morning Brief synthesis, story persistence, and Telegram rendering (L4)."""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.common.schemas import ACTIVE_TOPICS, MorningSectionSummary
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
from src.pipeline.story_enricher import verify_morning_headlines

logger = logging.getLogger(__name__)
_TRANSIENT_FAILURES = (QuotaExceededError, RateLimitCooldownError, TransientLLMError)
_MAX_ITEMS_PER_SECTION = 5

def _esc(value: Any) -> str:
    return html.escape(str(value or "").strip(), quote=True)

def _by_active_topic(by_topic: dict[str, list[dict[str, Any]]] | None) -> dict[str, list[dict[str, Any]]]:
    data = by_topic or {}
    return {topic: list(data.get(topic) or []) for topic in ACTIVE_TOPICS}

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

def _fallback_topic_section(
    topic: str, rows: list[dict[str, Any]], window_hours: int
) -> dict[str, Any]:
    items = []
    for row in rows[:3]:
        title = str(row.get("title_zh") or row.get("raw_title") or "Untitled").strip()[:150]
        brief = _truncate_sentence(str(row.get("summary_zh") or "").strip(), limit=420) or "详见原文条目。"
        items.append({
            "headline": title, "brief": brief, "entry_ids": [int(row["id"])],
            "storyline_key": str(row.get("storyline_key") or "")[:80],
        })
    overview = (
        f"⚠️ 本板块 AI 综合临时降级为精选摘要（过去 {window_hours} 小时选取前 {len(items)} 条"
        "高信号条目，未做跨源聚类）。"
    )
    return {"topic": topic, "items": items, "overview": overview}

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
        blocks.append(f"<b>【{label}】</b>\n{_esc(section['overview'])}")
        for item in section["items"]:
            lines = [
                f"• <code>[{item['story_code']}]</code> <b>{_esc(item['headline'])}</b>",
                _esc(item["brief"]),
            ]
            links = _source_links(item, entries_by_id)
            if links:
                lines.append(f"🔗 {item['story_code']}: " + " / ".join(links))
            blocks.append("\n".join(lines))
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
                "web_sources": sources,
            })
    return stories

def _render_markdown(
    run_key: str, sections: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]]
) -> str:
    lines = [f"# Intel Hub Morning Brief — {run_key} (07:15 UK)", ""]
    for section in sections:
        label = TOPIC_LABELS.get(section["topic"], section["topic"])
        lines.extend([f"## {label} (`{section['topic']}`)", "", f"**概览**: {section['overview']}", ""])
        for item in section["items"]:
            refs: list[str] = []
            for entry_id in item["entry_ids"][:4]:
                row = entries_by_id.get(entry_id) or {}
                title = str(row.get("title_zh") or row.get("raw_title") or f"#{entry_id}")[:100]
                url = safe_http_url(row.get("url"))
                refs.append(f"[{title}]({url})" if url else title)
            lines.extend([f"### [{item['story_code']}] {item['headline']}", f"- **要点**: {item['brief']}"])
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

async def _synthesize_topic(
    *, llm_client: LLMClient, target_date: str, topic: str, rows: list[dict[str, Any]],
    web_context: list[dict[str, Any]], ref_ms: int, on_progress: Callable[[], None] | None,
) -> dict[str, Any]:
    sys_p, usr_p = build_morning_topic_prompts(
        uk_date=target_date, topic=topic, entries=rows, web_context=web_context, now_ms=ref_ms)
    result = await llm_client.complete_json(
        stage="morning_brief", system_prompt=sys_p, user_prompt=usr_p,
        schema_cls=MorningSectionSummary, max_tokens=16384)
    allowed = {int(row["id"]) for row in rows}
    items = []
    for item in result.items[:_MAX_ITEMS_PER_SECTION]:
        headline, brief = str(item.headline).strip(), str(item.brief).strip()
        if not headline or not brief:
            continue
        items.append({
            "headline": headline, "brief": brief,
            "entry_ids": [i for i in item.entry_ids if i in allowed],
            "storyline_key": item.storyline_key,
        })
    if not items:
        raise SchemaValidationError(f"Morning topic '{topic}' returned no usable items")
    overview = str(result.overview).strip() or (
        f"{TOPIC_LABELS.get(topic, topic)}方面，以下 {len(items)} 条是隔夜最值得关注的变化。")
    _safe_progress(on_progress)
    return {"topic": topic, "overview": overview, "items": items}

async def _synthesize_sections(
    *, llm_client: LLMClient, target_date: str, by_topic: dict[str, list[dict[str, Any]]],
    web_context: list[dict[str, Any]], window_hours: int, ref_ms: int,
    concurrency: int, on_progress: Callable[[], None] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    active = [(topic, rows) for topic in ACTIVE_TOPICS if (rows := by_topic.get(topic))]
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, dict[str, Any] | None] = {}
    failures: dict[str, BaseException] = {}

    async def run_one(topic: str, rows: list[dict[str, Any]]) -> None:
        async with semaphore:
            try:
                results[topic] = await _synthesize_topic(
                    llm_client=llm_client, target_date=target_date, topic=topic, rows=rows,
                    web_context=web_context, ref_ms=ref_ms, on_progress=on_progress)
            except _TRANSIENT_FAILURES + (SchemaValidationError,) as exc:
                failures[topic] = exc
                logger.warning("Morning topic '%s' degraded (%s): %s", topic, type(exc).__name__, exc)

    async with asyncio.TaskGroup() as group:
        for topic, rows in active:
            group.create_task(run_one(topic, rows))

    transient = [exc for exc in failures.values() if isinstance(exc, _TRANSIENT_FAILURES)]
    succeeded = sum(1 for topic, _ in active if results.get(topic) is not None)
    if succeeded == 0 and transient:
        raise transient[-1]

    sections: list[dict[str, Any]] = []
    degraded: list[str] = []
    for topic, rows in active:
        if topic in failures:
            sections.append(_fallback_topic_section(topic, rows, window_hours))
            degraded.append(topic)
        elif results.get(topic) is not None:
            sections.append(results[topic])  # type: ignore[arg-type]
    return sections, degraded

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

async def run_morning_brief(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, story_repo: Any,
    markdown_archive: Any, web_search: Any | None = None, digest_min_score: int = 6,
    window_hours: int = 16, tavily_budget: int = 6, uk_date: str | None = None,
    now_ms: int | None = None, concurrency: int = 2,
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
    fetch_kwargs: dict[str, Any] = {
        "since_ms": window_start_ms,
        "min_score": digest_min_score,
        "limit_per_topic": 12,
    }
    if exclude_source_ids:
        fetch_kwargs["exclude_source_ids"] = exclude_source_ids
    by_topic = _by_active_topic(await intel_repo.fetch_recent_by_topic(**fetch_kwargs))
    if not any(by_topic.values()):
        return await _empty_morning_result(
            run_key=run_key, target_date=target_date, window_start_ms=window_start_ms,
            ref_ms=ref_ms, digest_min_score=digest_min_score, window_hours=window_hours,
            digest_repo=digest_repo, markdown_archive=markdown_archive)

    by_topic = await _hydrate_by_topic(intel_repo, by_topic)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    top_entries = sorted(
        entries_by_id.values(),
        key=lambda row: (-int(row.get("importance_score") or 0), -int(row.get("published_at_ms") or 0)))
    web_context = await _morning_web_context(web_search, top_entries, tavily_budget)
    sections, degraded_topics = await _synthesize_sections(
        llm_client=llm_client, target_date=target_date, by_topic=by_topic,
        web_context=web_context, window_hours=window_hours, ref_ms=ref_ms,
        concurrency=concurrency, on_progress=on_progress)
    return await _finalize_morning(
        run_key=run_key, target_date=target_date, sections=sections, entries_by_id=entries_by_id,
        window_start_ms=window_start_ms, ref_ms=ref_ms, story_repo=story_repo,
        digest_repo=digest_repo, markdown_archive=markdown_archive, degraded_topics=degraded_topics,
        window_hours=window_hours, html_briefing_enabled=html_briefing_enabled,
        html_embed_fonts=html_embed_fonts, fonts_dir=fonts_dir, raw_repo=raw_repo,
        llm_client=llm_client, concurrency=concurrency,
        html_bilingual_enabled=html_bilingual_enabled, phase_deadline_mono=phase_deadline_mono)
