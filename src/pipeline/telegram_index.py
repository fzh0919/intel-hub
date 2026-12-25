"""The Telegram message that announces a briefing: a quick read and the index of its stories (L4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from src.common.issue_clock import issue_time
from src.common.topics import ACTIVE_TOPICS, TOPIC_LABELS
from src.pipeline.evidence import evidence_labels
from src.pipeline.html_blocks import _esc
from src.pipeline.html_renderer import (
    _code_parts, _group, _is_ordinary_follow_up, _ranked_highlights, clean_ai_opener,
)

_QUICK_READ_CHARS = 90
_QUICK_READ_FROM = 3
_SENTENCE_RE = re.compile(r".*?[。！？!?](?=\D|$)")


def _split_block(block: str, max_chars: int) -> list[str]:
    if len(block) <= max_chars:
        return [block]
    pieces: list[str] = []
    current = ""
    for line in block.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            pieces.append(current)
        while len(line) > max_chars:
            pieces.append(line[:max_chars])
            line = line[max_chars:]
        current = line
    if current:
        pieces.append(current)
    return pieces


def _pack(blocks: list[str], header: str, max_chars: int) -> list[str]:
    pages: list[str] = []
    current = header
    for block in blocks:
        for piece in _split_block(block, max_chars):
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= max_chars:
                current = candidate
                continue
            if current:
                pages.append(current)
            current = piece
    if current:
        pages.append(current)
    return pages


def _first_sentence(text: Any) -> str:
    """The opening sentence of a story, cut at a comma when it is long."""
    line = clean_ai_opener(str(text or "")).split("\n", 1)[0].strip()
    match = _SENTENCE_RE.match(line)
    sentence = match[0] if match else line
    if len(sentence) <= _QUICK_READ_CHARS:
        return sentence
    cut = max(sentence.rfind(mark, 0, _QUICK_READ_CHARS) for mark in "，,；")
    return f"{sentence[: cut if cut > 30 else _QUICK_READ_CHARS - 1]}…"


def _quick_read(stories: list[dict[str, Any]], edition: str, entries_by_id: dict[int, dict[str, Any]]) -> list[str]:
    """The three leading stories in one sentence each, taken from the finished text."""
    pool = [story for story in stories or [] if isinstance(story, dict) and not _is_ordinary_follow_up(story)]
    deep = [story for story in pool if str(story.get("tier") or "deep") != "brief"]
    lines: list[str] = []
    for index, story in enumerate(_ranked_highlights(deep or pool, entries_by_id), start=1):
        sentence = _first_sentence(story.get("facts_text") or story.get("brief"))
        if not sentence:
            continue
        ask = _code_parts(story.get("story_code"), index, edition)[1]
        label = evidence_labels(story)[0]
        source = f" <i>{_esc(label)}</i>" if label else ""
        lines.append(f"{len(lines) + 1}. <b>{_esc(story.get('headline'))}</b> <code>[{ask}]</code>\n{_esc(sentence)}{source}")
    return ["<b>30 秒速览</b>\n" + "\n".join(lines)] if len(pool) > _QUICK_READ_FROM and lines else []


def render_concise_telegram_chunks(*, edition: str, target_date: str, stories: list[dict[str, Any]],
                                   degraded_topics: Sequence[str] = (),
                                   entries_by_id: dict[int, dict[str, Any]] | None = None) -> list[str]:
    """Build the concise Telegram index message (auto-splitting at 3800 chars)."""
    label = "晨报速览" if edition == "morning" else "深度晚报"
    when = issue_time(edition)
    header = f"<b>Intel Hub {label} · {_esc(target_date)} ({when})</b>"
    blocks: list[str] = []
    if degraded_topics:
        names = "、".join(_esc(TOPIC_LABELS.get(topic, topic)) for topic in degraded_topics)
        blocks.append(f"<i>⚠️ 以下板块为降级摘要：{names}</i>")
    blocks.extend(_quick_read(stories, edition, entries_by_id or {}))
    grouped = _group([story for story in (stories or []) if isinstance(story, dict)])
    for topic in ACTIVE_TOPICS:
        rows = grouped.get(topic) or []
        if not rows:
            if edition == "morning":
                blocks.append(f"<b>【{_esc(TOPIC_LABELS[topic])}】</b>\n暂无隔夜新增")
            continue
        lines = [f"<b>【{_esc(TOPIC_LABELS[topic])}】</b>"]
        asks = [_code_parts(s.get("story_code"), i, edition)[1] for i, s in enumerate(rows, start=1)]
        if edition == "evening":
            deep_rows = [(a, s) for a, s in zip(asks, rows) if str(s.get("tier") or "deep") != "brief"]
            brief_rows = [(a, s) for a, s in zip(asks, rows) if str(s.get("tier") or "deep") == "brief"]
            for ask, story in deep_rows:
                arrow = " ↑" if story.get("upgraded_from_morning") else ""
                lines.append(f"• <code>[{ask}]</code> {_esc(story.get('headline'))}{arrow}")
            if brief_rows:
                lines.append("<i>简讯：</i>")
                for ask, story in brief_rows:
                    lines.append(f"◦ <code>[{ask}]</code> {_esc(story.get('headline'))}")
        else:
            for index, story in enumerate(rows, start=1):
                _, ask = _code_parts(story.get("story_code"), index, edition)
                arrow = " ↑" if story.get("upgraded_from_morning") else ""
                lines.append(f"• <code>[{ask}]</code> {_esc(story.get('headline'))}{arrow}")
        blocks.append("\n".join(lines))
    sample_code = "M1" if edition == "morning" else "E1"
    blocks.append(f"<i>📎 完整排版与图表见下方离线网页附件 · 点下方编号看详情，或发“{sample_code} 加上你的问题”追问</i>")
    return _pack(blocks, header, 3800)
