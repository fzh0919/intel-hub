"""Evening Digest Telegram/Markdown rendering and resume helpers (L4)."""

from __future__ import annotations

import html
import json
import logging
from typing import Any

from src.common.schemas import ACTIVE_TOPICS
from src.pipeline.briefing_html import (
    TOPIC_LABELS, format_html_link, safe_http_url, split_telegram_html,
)

logger = logging.getLogger(__name__)


def _esc(value: Any) -> str:
    return html.escape(str(value or "").strip(), quote=True)


def _fallback_prior_label(ref: str) -> str:
    """Convert `<YYYY-MM-DD>-pm:E6` to `MM-DD 晚 E6` (fallback until briefing_html provides it)."""
    text = str(ref or "").strip()
    run_key, sep, code = text.partition(":")
    if not sep:
        return text
    date_part, dash, suffix = run_key.rpartition("-")
    tokens = date_part.split("-")
    period = {"pm": "晚", "am": "早"}.get(suffix.strip().lower())
    if not dash or len(tokens) != 3 or period is None:
        return text
    return f"{tokens[1]}-{tokens[2]} {period} {code.strip().upper()}"


def format_prior_label(ref: str) -> str:
    """Delegate to the shared briefing_html helper when present; else local equivalent."""
    try:
        from src.pipeline import briefing_html as helpers
    except ImportError:
        helpers = None
    fn = getattr(helpers, "format_prior_label", None) if helpers is not None else None
    return str(fn(ref)) if callable(fn) else _fallback_prior_label(ref)


def format_follow_up_line(story: dict[str, Any], *, html: bool = False) -> str:
    """Render the one-line follow-up `↻ 跟进 [E7] <increment> · 前情 12-18 晚 E6`."""
    try:
        from src.pipeline import briefing_html as helpers
    except ImportError:
        helpers = None
    fn = getattr(helpers, "format_follow_up_line", None) if helpers is not None else None
    if callable(fn):
        return str(fn(story, html=html))
    code = str(story.get("story_code") or "").strip()
    increment = str(story.get("facts_text") or "").strip()
    prior = format_prior_label(str(story.get("follow_up_of") or ""))
    if html:
        return (f"↻ 跟进 [{_esc(code)}] {_esc(increment)}"
                f" · 前情 {_esc(prior)}")
    return f"↻ 跟进 [{code}] {increment} · 前情 {prior}"


def _is_follow_up(story: dict[str, Any]) -> bool:
    return bool(str(story.get("follow_up_of") or "").strip())


def is_ordinary_follow_up(story: dict[str, Any]) -> bool:
    return _is_follow_up(story) and not bool(story.get("major_turn"))


def is_major_turn(story: dict[str, Any]) -> bool:
    return _is_follow_up(story) and bool(story.get("major_turn"))


def _major_turn_tag(story: dict[str, Any]) -> str:
    return f"跟进 · 重大进展 · 前情 {format_prior_label(str(story.get('follow_up_of') or ''))}"


def _render_story_block(story: dict[str, Any]) -> list[str]:
    if is_ordinary_follow_up(story):
        return [format_follow_up_line(story, html=True)]
    major = f" <i>{_esc(_major_turn_tag(story))}</i>" if is_major_turn(story) else ""
    if str(story.get("tier") or "deep") == "brief":
        return [f"<b>[{story['story_code']}] {_esc(story['headline'])}</b> <i>(简讯)</i>{major}",
                f"<b>简讯：</b>{_esc(story['facts_text'])}"]
    tags = (" <i>(早报追踪升级)</i>" if story.get("upgraded_from_morning") else ""
            ) + (" <i>(GitHub 前沿项目)</i>" if story.get("is_github_spotlight") else "") + major
    blocks = [f"<b>[{story['story_code']}] {_esc(story['headline'])}</b>{tags}",
              f"<b>事实：</b>{_esc(story['facts_text'])}"]
    if str(story.get("perspectives_text") or "").strip():
        blocks.append(f"<b>立场：</b>{_esc(story['perspectives_text'])}")
    if str(story.get("community_text") or "").strip():
        blocks.append(f"<b>社区与大佬：</b>{_esc(story['community_text'])}")
    return blocks


def _topic_chunks(topic: str, position: int, target_date: str, rows: list[dict[str, Any]]) -> list[str]:
    label = _esc(TOPIC_LABELS.get(topic, topic))
    if not rows:
        return [f"<b>【{label}】晚报 · {_esc(target_date)}</b>\n今日暂无高信号更新。"]
    header = f"<b>【{label}】晚报 · {_esc(target_date)}</b> ({position}/4)"
    blocks = [block for story in rows for block in _render_story_block(story)]
    refs = [
        f"• <code>[{story['story_code']}]</code> "
        + " · ".join(format_html_link(label, url) for label, url in story["links"])
        for story in rows if story.get("links")
    ]
    if refs:
        blocks.append("<b>参考链接：</b>\n" + "\n".join(refs))
    blocks.append("<i>💬 回复 /ask E1 可针对任意条目深入追问</i>")
    if len(header) + sum(len(block) + 2 for block in blocks) <= 3800:
        return ["\n\n".join([header, *blocks])]
    return split_telegram_html(blocks, header=header, max_chars=3800)


def _render_markdown(run_key: str, stories: list[dict[str, Any]]) -> str:
    lines = [f"# Intel Hub Evening Deep Digest — {run_key} (20:00 UK)", ""]
    for topic in ACTIVE_TOPICS:
        rows = [story for story in stories if story["topic"] == topic]
        if not rows:
            continue
        lines.extend([f"## {TOPIC_LABELS.get(topic, topic)} (`{topic}`)", ""])
        for story in rows:
            if is_ordinary_follow_up(story):
                lines.extend([f"- {format_follow_up_line(story, html=False)}", ""])
                continue
            major = f" ({_major_turn_tag(story)})" if is_major_turn(story) else ""
            if str(story.get("tier") or "deep") == "brief":
                lines.extend([f"### [{story['story_code']}] {story['headline']} (简讯){major}",
                              f"- **简讯**: {story['facts_text']}"])
                first_link = (story.get("links") or [None])[0]
                url = first_link[1] if isinstance(first_link, (list, tuple)) and len(first_link) == 2 else None
                if not url and story.get("web_sources"):
                    url = (story["web_sources"][0] or {}).get("url")
                valid = safe_http_url(str(url or ""))
                if valid:
                    lines.append(f"- **原文**: [原文链接]({valid})")
                lines.append("")
                continue
            lines.extend([f"### [{story['story_code']}] {story['headline']}{major}",
                          f"- **事实**: {story['facts_text']}"]
                         + ([f"- **立场**: {story['perspectives_text']}"] if story.get("perspectives_text") else [])
                         + ([f"- **社区与大佬**: {story['community_text']}"] if story.get("community_text") else []))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_existing_pending(target_date: str, existing: dict[str, Any]) -> dict[str, Any]:
    md_body, raw_chunks = str(existing.get("digest_markdown") or ""), existing.get("telegram_chunks_json")
    chunks: list[str] = []
    if raw_chunks:
        try:
            parsed = json.loads(str(raw_chunks))
            chunks = [str(item) for item in parsed if str(item).strip()] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            logger.warning("Digest %s has invalid telegram_chunks_json; falling back to markdown", target_date)
    if not chunks:
        chunks = split_telegram_html([html.escape(line, quote=True) for line in md_body.splitlines() if line.strip()])
    return {"status": "synthesized_pending_send", "uk_date": target_date,
            "entry_count": int(existing.get("item_count") or 0), "digest_markdown": md_body,
            "archive_path": str(existing.get("archive_path") or ""), "telegram_chunks": chunks,
            "sent_chunks": int(existing.get("sent_chunks") or 0),
            "html_archive_path": str(existing.get("html_archive_path") or "") or None,
            "telegram_doc_sent": int(existing.get("telegram_doc_sent") or 0)}


def _resume_existing_digest(existing: dict[str, Any] | None, run_key: str) -> dict[str, Any] | None:
    """Return a resumable/already-sent result for rows that must not be overwritten."""
    if not existing:
        return None
    if existing.get("status") == "SENT":
        return {"status": "already_sent", "uk_date": run_key, "entry_count": existing.get("item_count", 0),
                "telegram_chunks": [], "sent_chunks": int(existing.get("sent_chunks") or 0)}
    if existing.get("status") == "SYNTHESIZED" or int(existing.get("sent_chunks") or 0) > 0:
        return _render_existing_pending(run_key, existing)
    return None


async def _legacy_pm_resume(digest_repo: Any, plain_date: str) -> dict[str, Any] | None:
    """Resume a pre-v0.2.0 YYYY-MM-DD SYNTHESIZED row so schedulers can drain it."""
    legacy = await digest_repo.get_digest(plain_date)
    if not legacy or legacy.get("status") == "SENT":
        return None
    if legacy.get("status") == "SYNTHESIZED" or int(legacy.get("sent_chunks") or 0) > 0:
        return _render_existing_pending(plain_date, legacy)
    return None
