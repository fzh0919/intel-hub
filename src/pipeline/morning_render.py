"""Morning Brief Telegram and Markdown rendering (L4)."""

from __future__ import annotations

import html
from typing import Any

from src.common.issue_clock import issue_time
from src.common.topics import TOPIC_LABELS
from src.pipeline.briefing_html import (
    format_follow_up_line, format_html_link, format_prior_label, safe_http_url, split_telegram_html,
)
from src.pipeline.evening_render import _esc, is_ordinary_follow_up
from src.pipeline.evidence import evidence_labels

_EMPTY_TOPIC_TEXT = "暂无隔夜新增"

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
    header = f"<b>早报速览 · {_esc(target_date)} ({issue_time('morning')})</b>"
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
    blocks.append(f"<i>💬 回复 /ask M1 可追问单条详情，晚间 {issue_time('evening')} 对持续发酵事件做深度拆解</i>")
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
                "enrichment_stats": item.get("enrichment_stats") or {},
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
    lines = [f"# Intel Hub Morning Brief — {run_key} ({issue_time('morning')})", ""]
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
            label = evidence_labels(item)[0]
            lines.extend([heading, f"- **要点**: {item['brief']}", *([f"- **依据**: {label}"] if label else [])])
            refs = _markdown_refs(item, entries_by_id)
            if refs:
                lines.append(f"- **来源**: {'; '.join(dict.fromkeys(refs))}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
