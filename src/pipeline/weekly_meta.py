"""Stage 4 Sunday 21:30 UK weekly trajectory meta-review (L4)."""

from __future__ import annotations

import html
import json
import logging
import re
from collections import Counter
from typing import Any

from src.common.schemas import WeeklyMetaResult
from src.common.time_utils import ms_to_uk_date, ms_to_uk_week_key, now_utc_ms, uk_window_start_ms
from src.pipeline.briefing_prompts import build_weekly_trajectory_prompts
from src.pipeline.digest_synthesizer import split_telegram_html
from src.pipeline.llm_client import LLMClient

logger = logging.getLogger(__name__)

_PARAGRAPH_LIMIT = 2500
_MAX_STORIES = 60

def _esc(value: Any) -> str:
    return html.escape(str(value or "").strip(), quote=True)

def _render_weekly_markdown(week_key: str, result: WeeklyMetaResult, item_count: int) -> str:
    lines = [f"# Intel Hub Weekly Meta-Review — {week_key}", "", f"**{result.headline}** (基于过去 7 天 {item_count} 条高信号记录)", ""]
    for idx, trajectory in enumerate(result.trajectories, start=1):
        lines.extend([
            f"## {idx}. {trajectory.title} (`{trajectory.topic}`)",
            f"- **时间线**: {trajectory.timeline_zh}",
            f"- **当前状态**: {trajectory.current_state_zh}",
        ])
        if trajectory.watch_next_zh:
            lines.append(f"- **接下来看**: {trajectory.watch_next_zh}")
        lines.append("")
    if result.narrative_shifts:
        lines.extend(["## 趋势变化 (Narrative Shifts)", *[f"- {s}" for s in result.narrative_shifts], ""])
    if result.recurring_signals:
        lines.extend(["## 反复信号 (Recurring Signals)", *[f"- {s}" for s in result.recurring_signals], ""])
    if result.source_quality_notes:
        lines.extend(["## 信源质量 (Source Quality)", *[f"- {s}" for s in result.source_quality_notes], ""])
    lines.extend(["## 深度复盘", "", result.summary_markdown.strip(), ""])
    return "\n".join(lines)

def _paragraph_blocks(text: str, limit: int = _PARAGRAPH_LIMIT) -> list[str]:
    """Split long free text into paragraph blocks that each fit one Telegram chunk."""
    blocks: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        paragraph = paragraph.strip()
        while len(paragraph) > limit:
            blocks.append(paragraph[:limit])
            paragraph = paragraph[limit:]
        if paragraph:
            blocks.append(paragraph)
    return blocks

def _trajectory_blocks(result: WeeklyMetaResult) -> list[str]:
    blocks = []
    for idx, trajectory in enumerate(result.trajectories, start=1):
        blocks.extend([
            f"<b>{idx}. {_esc(trajectory.title)}</b>",
            _esc(trajectory.timeline_zh),
            f"<b>当前状态：</b>{_esc(trajectory.current_state_zh)}",
        ])
        if trajectory.watch_next_zh:
            blocks.append(f"<b>接下来看：</b>{_esc(trajectory.watch_next_zh)}")
    return blocks

def _render_weekly_telegram_chunks(week_key: str, result: WeeklyMetaResult, item_count: int) -> list[str]:
    blocks = [f"<b>{_esc(result.headline)}</b>\n<i>样本：{item_count} 条高信号记录</i>"]
    trajectories = _trajectory_blocks(result)
    if trajectories:
        blocks.append("<b>【本周核心主线走势】</b>")
        blocks.extend(trajectories)
    trend_lines = []
    if result.narrative_shifts:
        trend_lines.append("<b>趋势变化：</b>\n" + "\n".join(f"• {_esc(s)}" for s in result.narrative_shifts))
    if result.recurring_signals:
        trend_lines.append("<b>反复信号：</b>\n" + "\n".join(f"• {_esc(s)}" for s in result.recurring_signals))
    if result.source_quality_notes:
        trend_lines.append("<b>信源质量：</b>\n" + "\n".join(f"• {_esc(s)}" for s in result.source_quality_notes))
    if trend_lines:
        blocks.append("<b>【趋势变化与反复信号】</b>")
        blocks.extend(trend_lines)
    summary_blocks = _paragraph_blocks(result.summary_markdown)
    if summary_blocks:
        blocks.append("<b>【深度复盘】</b>")
        blocks.extend(_esc(block) for block in summary_blocks)
    return split_telegram_html(
        blocks, header=f"<b>Intel Hub 周度复盘 · {_esc(week_key)}</b>", max_chars=3800
    )

def _stored_weekly_result(existing: dict[str, Any], week_key: str) -> dict[str, Any] | None:
    raw = existing.get("telegram_chunks_json")
    if not raw:
        return None
    try:
        stored = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if not isinstance(stored, list) or not stored:
        return None
    return {
        "status": "synthesized",
        "week_key": week_key,
        "item_count": int(existing.get("item_count") or 0),
        "review_markdown": str(existing.get("review_markdown") or ""),
        "archive_path": str(existing.get("archive_path") or ""),
        "telegram_chunks": [str(item) for item in stored],
    }

async def _empty_weekly_result(
    *, target_week: str, min_score: int, digest_repo: Any, markdown_archive: Any
) -> dict[str, Any]:
    quiet_md = f"# Intel Hub Weekly Review - {target_week}\n\n过去 7 天暂无达到阈值（score >= {min_score}）的高信号条目。\n"
    archive_path = markdown_archive.write_weekly(target_week, quiet_md)
    chunks = [f"<b>Intel Hub 周度复盘 ({_esc(target_week)})</b>\n过去 7 天暂无高信号条目。"]
    await digest_repo.save_weekly_review(
        week_key=target_week, item_count=0,
        review_markdown=quiet_md, archive_path=str(archive_path),
        sent_at_ms=None, telegram_chunks=chunks,
    )
    return {
        "status": "empty",
        "week_key": target_week,
        "item_count": 0,
        "review_markdown": quiet_md,
        "archive_path": str(archive_path),
        "telegram_chunks": chunks,
    }

def _stories_from_digests(daily_digests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stories = []
    for idx, row in enumerate(daily_digests, start=1):
        digest_md = str(row.get("digest_markdown") or "")
        uk_date = str(row.get("uk_date") or "")
        stories.append({
            "uk_date": uk_date,
            "story_code": f"D{idx}",
            "topic": "general",
            "headline": f"Daily digest {uk_date}".strip(),
            "storyline_key": "",
            "facts": digest_md[:2000],
        })
    return stories

def _sample_across_days(stories: list[dict[str, Any]], limit: int = _MAX_STORIES) -> list[dict[str, Any]]:
    """Return stories in chronological order, giving every day of the week an equal share."""
    ordered = sorted(stories, key=lambda row: (
        str(row.get("uk_date") or ""), int(row.get("created_at_ms") or 0), int(row.get("id") or 0)))
    seen_per_day: Counter[str] = Counter()
    ranked: list[tuple[int, int]] = []
    for position, row in enumerate(ordered):
        day = str(row.get("uk_date") or "")
        ranked.append((seen_per_day[day], position))
        seen_per_day[day] += 1
    return [ordered[position] for position in sorted(position for _, position in sorted(ranked)[:limit])]

async def _load_weekly_stories(
    story_repo: Any | None, digest_repo: Any, *, since_ms: int, since_uk_date: str
) -> list[dict[str, Any]]:
    stories: list[dict[str, Any]] = []
    if story_repo is not None:
        try:
            stories = await story_repo.list_recent_stories(
                since_ms=since_ms, edition="evening", limit=100, tier="deep"
            )
        except Exception as exc:  # story table may predate this deploy; daily digests still suffice
            logger.warning("list_recent_stories failed; falling back to digests: %s", type(exc).__name__)
    if stories:
        return stories
    lister = getattr(digest_repo, "list_recent_digests", None)
    if lister is None:
        return []
    return _stories_from_digests(await lister(since_uk_date=since_uk_date, limit=7))

async def run_weekly_meta(
    *,
    llm_client: LLMClient,
    intel_repo: Any,
    digest_repo: Any,
    markdown_archive: Any,
    story_repo: Any | None = None,
    week_key: str | None = None,
    min_score: int = 6,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run Sunday weekly trajectory review idempotently and archive Markdown."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    target_week = week_key or ms_to_uk_week_key(ref_ms)

    existing = await digest_repo.get_weekly_review(target_week)
    if existing and existing.get("telegram_sent_at_ms"):
        return {"status": "already_sent", "week_key": target_week, "telegram_chunks": []}
    if existing is not None:
        stored = _stored_weekly_result(existing, target_week)
        if stored is not None:
            return stored

    since_ms = uk_window_start_ms(days_back=7, reference_ms=ref_ms)
    since_uk_date = ms_to_uk_date(since_ms)
    entries = await intel_repo.fetch_recent_for_weekly(since_ms=since_ms, min_score=min_score, limit=40)
    stories = await _load_weekly_stories(
        story_repo, digest_repo, since_ms=since_ms, since_uk_date=since_uk_date
    )
    if not entries and not stories:
        return await _empty_weekly_result(
            target_week=target_week,
            min_score=min_score,
            digest_repo=digest_repo,
            markdown_archive=markdown_archive,
        )

    stories = _sample_across_days(stories)
    sys_p, usr_p = build_weekly_trajectory_prompts(
        week_key=target_week, stories=stories, top_entries=entries, now_ms=ref_ms
    )
    result = await llm_client.complete_json(
        stage="weekly_meta", system_prompt=sys_p, user_prompt=usr_p,
        schema_cls=WeeklyMetaResult, max_tokens=30720,
    )
    full_md = _render_weekly_markdown(target_week, result, len(entries))
    archive_path = markdown_archive.write_weekly(target_week, full_md)
    chunks = _render_weekly_telegram_chunks(target_week, result, len(entries))
    await digest_repo.save_weekly_review(
        week_key=target_week, item_count=len(entries),
        review_markdown=full_md, archive_path=str(archive_path), sent_at_ms=None,
        telegram_chunks=chunks,
    )
    return {
        "status": "synthesized",
        "week_key": target_week,
        "item_count": len(entries),
        "review_markdown": full_md,
        "archive_path": str(archive_path),
        "telegram_chunks": chunks,
    }
