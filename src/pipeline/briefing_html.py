"""Shared offline HTML briefing rendering and archiving for digests (L4).

All HTML generation is best-effort: any render, font or archive failure logs a
warning and returns the caller's full-text Telegram chunks unchanged so
intelligence delivery never blocks on the visual layer.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from html import escape as _html_escape
from pathlib import Path
from typing import Any

from src.common.topics import TOPIC_LABELS
from src.pipeline.font_subsetter import build_embedded_font_css
from src.pipeline.html_blocks import safe_http_url
from src.pipeline.html_i18n import format_prior_labels
from src.pipeline.html_options import HtmlOptions
from src.pipeline.html_renderer import render_evening_html, render_morning_html
from src.pipeline.html_story import format_cn_masthead_date
from src.pipeline.telegram_index import render_concise_telegram_chunks
from src.pipeline.html_translator import translate_evening_stories, translate_morning_sections

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_UI_SUBSET_TEXT = (
    "跟进 重大进展 前情 暂无隔夜新增 早 晚 ↻ 事实 多源印证（家） 单一来源 仅社区讨论 未复核 数字未能核对"
    " 30 秒速览 上一期 上一条 下一条 展开全文 约 分钟 收起 全部展开 全部收起 跳到正文 因为你关注 深挖 复制命令 已复制 ★"
)


def format_prior_label(ref: str) -> str:
    """``2026-12-18-pm:E6`` -> ``12-18 晚 E6``; empty or invalid input -> ``""``."""
    return format_prior_labels(ref)[0]


def _follow_up_increment(story: dict[str, Any]) -> str:
    for key in ("brief", "facts_text", "headline"):
        text = str(story.get(key) or "").strip()
        if text:
            return text
    return ""


def format_follow_up_line(story: dict[str, Any], *, html: bool) -> str:
    """One-line follow-up: ``↻ 跟进 [M7] <increment> · 前情 12-18 晚 E6``."""
    data = story if isinstance(story, dict) else {}
    code = str(data.get("story_code") or "").strip().upper()
    increment = _follow_up_increment(data)
    if html:
        code = _html_escape(code, quote=True)
        increment = _html_escape(increment, quote=True)
    head = "↻ 跟进" + (f" [{code}]" if code else "")
    line = f"{head} {increment}" if increment else head
    prior = format_prior_label(str(data.get("follow_up_of") or ""))
    return f"{line} · 前情 {prior}" if prior else line


def format_html_link(label: str, url: str | None) -> str:
    """Render Telegram-safe HTML anchor or plain escaped label if URL is invalid."""
    valid_url = safe_http_url(url)
    if not valid_url:
        return html.escape(label, quote=True)
    return f'<a href="{html.escape(valid_url, quote=True)}">{html.escape(label, quote=True)}</a>'


def strip_html_tags(text: str) -> str:
    """Fallback plain-text converter if Telegram rejects HTML entities."""
    return html.unescape(_HTML_TAG_RE.sub("", text))


def split_telegram_html(blocks: list[str], *, header: str = "", max_chars: int = 3800) -> list[str]:
    """Greedily pack pre-escaped HTML blocks within Telegram's 4096-char ceiling."""
    pages: list[str] = []
    current = header.strip()
    for block in blocks:
        part = block.strip()
        if not part:
            continue
        candidate = f"{current}\n\n{part}" if current else part
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            pages.append(current)
            current = ""
        if len(part) <= max_chars:
            current = part
        else:
            plain_cut = html.escape(strip_html_tags(part)[: max_chars - 30], quote=True)
            pages.append(f"{plain_cut}\n...(完整内容见归档)")
    if current:
        pages.append(current)
    return pages


async def build_funnel_stats(
    raw_repo: Any | None,
    *,
    window_hours: int | None = None,
    selected_count: int | None = None,
    since_ms: int | None = None,
) -> dict[str, Any]:
    """Best-effort 0-token funnel counts for the HTML colophon; never raises."""
    stats: dict[str, Any] = {}
    if window_hours:
        stats["window_hours"] = int(window_hours)
    if selected_count is not None:
        stats["selected_count"] = int(selected_count)
    if raw_repo is None:
        return stats
    try:
        if since_ms is not None:
            counter = getattr(raw_repo, "count_ingested_since", None)
            if callable(counter):
                total = int(await counter(since_ms) or 0)
                if total:
                    stats["raw_count"] = total
        lister = getattr(raw_repo, "list_health", None)
        if callable(lister):
            health = await lister()
            if health:
                stats["sources"] = len(health)
    except Exception as exc:  # raw counts are cosmetic; omit them on any repo issue
        logger.warning("Funnel stats unavailable; omitting raw counts: %s", type(exc).__name__)
    return stats


async def embedded_font_css(
    display: str, body: str, fonts_dir: Path | None, enabled: bool
) -> str:
    """Build per-issue font CSS, degrading to system fonts without raising."""
    font_css, _meta = await build_embedded_font_css(
        display, body, fonts_dir=fonts_dir, enabled=enabled)
    return font_css


def _visual_blob_parts(vb: Any) -> tuple[list[str], list[str]]:
    """Extract display-font and body-font text fragments from a story's visual_blocks."""
    dump = getattr(vb, "model_dump", None)
    if callable(dump):
        vb = dump()
    if not isinstance(vb, dict):
        return [], []
    disp: list[str] = []
    body: list[str] = [str(vb.get("deck") or ""), str(vb.get("figures_note") or "")]
    for fig in vb.get("key_figures") or []:
        if isinstance(fig, dict):
            disp.append(str(fig.get("num") or ""))
    pos = vb.get("positions")
    if isinstance(pos, dict):
        body.append(str(pos.get("core_gap") or ""))
        for row in pos.get("rows") or []:
            if isinstance(row, dict):
                body.append(str(row.get("summary") or ""))
    prop = vb.get("proportion_bar")
    if isinstance(prop, dict):
        disp.append(str(prop.get("title") or ""))
        for seg in prop.get("segments") or []:
            if isinstance(seg, dict):
                disp.append(str(seg.get("value_text") or ""))
    tl = vb.get("timeline")
    if isinstance(tl, dict):
        body.extend(str(it.get("text") or "") for it in tl.get("items") or [] if isinstance(it, dict))
    cas = vb.get("cascade")
    if isinstance(cas, dict):
        body.extend(str(st.get("text") or "") for st in cas.get("steps") or [] if isinstance(st, dict))
    return disp, body


def morning_text_blob(sections: list[dict[str, Any]], *, target_date: str = "") -> tuple[str, str]:
    """Split morning sections into display-only and body character blobs."""
    items = [item for section in sections for item in section.get("items") or []]
    headlines = [str(item.get("headline") or "") for item in items]
    masthead = format_cn_masthead_date(target_date, "morning") if target_date else ""
    display = " ".join([masthead, *TOPIC_LABELS.values(), *headlines, _UI_SUBSET_TEXT])
    body = "\n".join(
        [str(item.get("brief") or "") for item in items]
        + headlines + [_UI_SUBSET_TEXT])
    return display, body


def evening_text_blob(stories: list[dict[str, Any]], *, target_date: str = "") -> tuple[str, str]:
    """Split evening stories into display-only and body character blobs."""
    headlines = [str(story.get("headline") or "") for story in stories]
    masthead = format_cn_masthead_date(target_date, "evening") if target_date else ""
    disp_parts: list[str] = [masthead, *TOPIC_LABELS.values(), *headlines, _UI_SUBSET_TEXT]
    body_parts: list[str] = [
        str(story.get(key) or "")
        for story in stories
        for key in ("facts_text", "perspectives_text", "community_text")
    ] + headlines + [_UI_SUBSET_TEXT]
    for story in stories:
        vb_disp, vb_body = _visual_blob_parts(story.get("visual_blocks"))
        disp_parts.extend(vb_disp)
        body_parts.extend(vb_body)
    return " ".join(disp_parts), "\n".join(body_parts)


def _can_translate(enabled: bool, llm_client: Any | None, archive: Any) -> bool:
    return enabled and llm_client is not None and callable(getattr(archive, "write_html", None))


async def _morning_translations(
    llm_client: Any, sections: list[dict[str, Any]], concurrency: int, phase_deadline_mono: float | None,
) -> dict[str, dict[str, Any]]:
    try:
        return await translate_morning_sections(
            llm_client=llm_client, sections=sections, concurrency=concurrency,
            phase_deadline_mono=phase_deadline_mono)
    except Exception as exc:  # translation must never cost us the Chinese HTML
        logger.warning("Morning HTML translation failed; rendering Chinese only: %s", type(exc).__name__)
        return {}


async def _evening_translations(
    llm_client: Any, stories: list[dict[str, Any]], photos_by_code: dict[str, dict[str, Any]] | None,
    concurrency: int, phase_deadline_mono: float | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    try:
        return await translate_evening_stories(
            llm_client=llm_client, stories=stories, photos_by_code=photos_by_code,
            concurrency=concurrency, phase_deadline_mono=phase_deadline_mono)
    except Exception as exc:  # translation must never cost us the Chinese HTML
        logger.warning("Evening HTML translation failed; rendering Chinese only: %s", type(exc).__name__)
        return {}, {}


async def render_morning_issue(
    *,
    run_key: str,
    target_date: str,
    sections: list[dict[str, Any]],
    stories: list[dict[str, Any]],
    entries_by_id: dict[int, dict[str, Any]],
    funnel_stats: dict[str, Any] | None,
    options: HtmlOptions,
    archive: Any,
    fallback_chunks: list[str],
    degraded_topics: Sequence[str] = (),
    llm_client: Any | None = None,
    concurrency: int = 3,
    phase_deadline_mono: float | None = None,
) -> tuple[list[str], Path | None]:
    """Render, persist and summarise the morning HTML; fall back on any error."""
    translations: dict[str, dict[str, Any]] = {}
    if _can_translate(options.bilingual, llm_client, archive):
        translations = await _morning_translations(llm_client, sections, concurrency, phase_deadline_mono)
    try:
        display, body = morning_text_blob(sections, target_date=target_date)
        font_css = await embedded_font_css(display, body, options.fonts_dir, options.embed_fonts)
        html_doc = render_morning_html(
            run_key=run_key, target_date=target_date, sections=sections, stories=stories,
            entries_by_id=entries_by_id, funnel_stats=funnel_stats, font_css=font_css,
            translations_by_code=translations, bot_username=options.bot_username)
        html_path = archive.write_html(run_key, html_doc)
        chunks = render_concise_telegram_chunks(
            edition="morning", target_date=target_date, stories=stories,
            degraded_topics=degraded_topics, entries_by_id=entries_by_id)
        return chunks, html_path
    except Exception as exc:  # HTML must never block intelligence delivery
        logger.warning("Morning HTML briefing failed; using full-text chunks: %s", type(exc).__name__)
        return fallback_chunks, None


async def render_evening_issue(
    *,
    run_key: str,
    target_date: str,
    stories: list[dict[str, Any]],
    entries_by_id: dict[int, dict[str, Any]],
    funnel_stats: dict[str, Any] | None,
    options: HtmlOptions,
    archive: Any,
    fallback_chunks: list[str],
    degraded_topics: Sequence[str] = (),
    photos_by_code: dict[str, dict[str, Any]] | None = None,
    llm_client: Any | None = None,
    concurrency: int = 3,
    phase_deadline_mono: float | None = None,
) -> tuple[list[str], Path | None]:
    """Render, persist and summarise the evening HTML; fall back on any error."""
    translations: dict[str, dict[str, Any]] = {}
    captions_en: dict[str, str] = {}
    if _can_translate(options.bilingual, llm_client, archive):
        translations, captions_en = await _evening_translations(
            llm_client, stories, photos_by_code, concurrency, phase_deadline_mono)
    try:
        display, body = evening_text_blob(stories, target_date=target_date)
        font_css = await embedded_font_css(display, body, options.fonts_dir, options.embed_fonts)
        html_doc = render_evening_html(
            run_key=run_key, target_date=target_date, stories=stories,
            entries_by_id=entries_by_id, funnel_stats=funnel_stats, font_css=font_css,
            photos_by_code=photos_by_code, translations_by_code=translations,
            photo_captions_en=captions_en, bot_username=options.bot_username)
        html_path = archive.write_html(run_key, html_doc)
        chunks = render_concise_telegram_chunks(
            edition="evening", target_date=target_date, stories=stories,
            degraded_topics=degraded_topics, entries_by_id=entries_by_id)
        return chunks, html_path
    except Exception as exc:  # HTML must never block intelligence delivery
        logger.warning("Evening HTML briefing failed; using full-text chunks: %s", type(exc).__name__)
        return fallback_chunks, None
