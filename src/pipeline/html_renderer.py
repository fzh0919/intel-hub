"""Deterministic offline HTML renderer for Intel Hub briefings (L4).

The LLM emits structured JSON only; every byte of HTML/CSS/SVG is generated
here and in :mod:`html_story`. All interpolated strings are escaped and every
link is an absolute http(s) URL.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from src.common.issue_clock import issue_time
from src.common.text_norm import first_sentence
from src.common.topics import TOPIC_LABELS, TOPIC_LABELS_EN
from src.pipeline.html_blocks import _esc
from src.pipeline.html_i18n import Loc, format_en_masthead_date, section_count_en
from src.pipeline.html_script import EDITORIAL_JS, THEME_JS
from src.pipeline.html_story import (
    Issue, _code_parts, _group, _is_ordinary_follow_up, _ranked_highlights, _sort_follow_ups, _topic_of, clean_ai_opener,
    format_cn_masthead_date, render_evening_story, render_morning_story,
)
from src.pipeline.html_styles import EDITORIAL_CSS


def _topic_label(loc: Loc, topic: str) -> str:
    return loc.ui(TOPIC_LABELS.get(topic, topic), TOPIC_LABELS_EN.get(topic, topic))


def _section_block(loc: Loc, topic: str, story_html: list[str], count_html: str) -> str:
    return (f'<section class="topic-sec" id="sec-{topic}"><div class="sec-head">'
            f'<h2>{_topic_label(loc, topic)}</h2><span>{count_html}</span></div>'
            f"{''.join(story_html)}</section>")


def _highlights_html(stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
                     edition: str, loc: Loc) -> str:
    pool = [s for s in stories if isinstance(s, dict)
            and not _is_ordinary_follow_up(s)
            and not (edition == "evening" and str(s.get("tier") or "deep") == "brief")]
    picked = _ranked_highlights(pool, entries_by_id)
    if not picked:
        return ""
    zh, en = "30 秒速览", "30-second read"
    rows = []
    for index, story in enumerate(picked, start=1):
        display, ask = _code_parts(story.get("story_code"), index, edition)
        key = "facts_text" if story.get("facts_text") else "brief"
        sentence = loc.first(ask, key, first_sentence(clean_ai_opener(str(story.get(key) or ""))))
        rows.append(f'<li><a href="#story-{ask}"><span class="lead-no">{display}</span>'
                    f'<span><b>{loc.field(ask, "headline", story.get("headline"))}</b>'
                    f'<span class="lead-text">{sentence}</span></span></a></li>')
    return (f'<section class="brief-lead"{loc.attr("aria-label", zh, en)}><p class="lead-kicker">{loc.ui(zh, en)}</p>'
            f'<ol class="lead-list">{"".join(rows)}</ol></section>')


def _nav_html(counts: list[tuple[str, int]], loc: Loc) -> str:
    links = "".join(f'<a href="#sec-{topic}">{_topic_label(loc, topic)}'
                    f'<span class="j-cnt">{count}</span></a>' for topic, count in counts)
    return f'<nav class="jump-line"{loc.attr("aria-label", "板块跳转", "Sections")}>{links}{_expand_button(loc)}</nav>'


def _expand_button(loc: Loc) -> str:
    return f'<button type="button" class="expand-all" aria-pressed="false">{loc.ui("全部展开", "Expand all")}</button>'


def _rail_html(groups: list[tuple[str, list[dict[str, Any]]]], edition: str, loc: Loc) -> str:
    blocks = []
    for topic, rows in groups:
        links = []
        for index, story in enumerate(rows, start=1):
            display, ask = _code_parts(story.get("story_code"), index, edition)
            css = "rail-link is-brief" if str(story.get("tier") or "deep") == "brief" else "rail-link"
            links.append(f'<a class="{css}" href="#story-{ask}"><i>{display}</i>'
                         f'<span>{loc.rail(ask, str(story.get("headline") or ""))}</span></a>')
        blocks.append(f'<div class="rail-group"><div class="rail-sec">{_topic_label(loc, topic)}</div>'
                      f'{"".join(links)}</div>')
    return _expand_button(loc) + "".join(blocks) if blocks else ""


def _previous_link(issue: Issue, target_date: str) -> str:
    """Link to the issue of the day before; the bot answers with its file."""
    try:
        previous = (date.fromisoformat(target_date) - timedelta(days=1)).isoformat()
    except ValueError:
        return ""
    link = issue.bot_link(f"{previous}{issue.run_key[10:]}")
    if not link:
        return ""
    label = issue.loc.ui("上一期", "Previous issue")
    return f'<a href="{_esc(link)}" target="_blank" rel="noopener noreferrer">{label}</a>'


def _document(*, issue: Issue, target_date: str, highlights: str, counts: list[tuple[str, int]],
              rail: str, main: str, funnel_stats: dict[str, Any] | None, font_css: str) -> str:
    loc, edition = issue.loc, issue.edition
    zh, en, en_brand = (("深度晚报", "Evening Dossier", "EVENING DOSSIER") if edition == "evening"
                        else ("晨报速览", "Morning Brief", "MORNING BRIEF"))
    title = f"Intel Hub {zh} · {target_date}"
    brand = loc.ui(f"INTEL HUB · {zh}", f"INTEL HUB · {en_brand}")
    date_label = loc.ui(format_cn_masthead_date(target_date, edition), format_en_masthead_date(target_date, edition))
    colophon = loc.colophon(issue.run_key, funnel_stats, sum(count for _, count in counts))
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-accent="oxblood" data-font="sm"{loc.html_attrs(title, f"Intel Hub {en} · {target_date}")}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{_esc(title)}</title>
<style>{font_css}
{EDITORIAL_CSS}</style>
<script>{THEME_JS}</script>
</head>
<body>
<a class="skip-link" href="#main">{loc.ui("跳到正文", "Skip to stories")}</a>
<div class="read-progress" id="read-progress" aria-hidden="true"></div>
<div class="shell">
<header class="mast">
  <div class="mast-bar">
    <span class="mast-brand">{brand}</span>
    <div class="mast-tools" role="group"{loc.attr("aria-label", "阅读设置", "Reading settings")}>
      <button type="button" class="tool-btn" id="btn-accent"{loc.attr("title", "切换主强调色（朱砂 / 墨蓝）", "Switch accent colour")}>{loc.ui("墨蓝", "Navy")}</button>
      <span class="tool-sep" aria-hidden="true">/</span>
      <button type="button" class="tool-btn" id="btn-font"{loc.attr("title", "切换字号", "Change text size")}>{loc.ui("字·小", "A-")}</button>
      <span class="tool-sep" aria-hidden="true">/</span>
      <button type="button" class="tool-btn" id="btn-theme"{loc.attr("title", "切换暖纸白 / 夜间", "Switch light / dark")}>{loc.ui("夜间", "Dark")}</button>{loc.lang_button()}
    </div>
  </div>
  <h1 class="mast-title">{date_label}</h1>
  <div class="mast-sub"><span>{issue_time(edition)}</span>{_previous_link(issue, target_date)}</div>
</header>
{highlights}
{_nav_html(counts, loc)}
<div class="layout-grid">
<aside class="rail-nav"{loc.attr("aria-label", "本期目录", "In this issue")}>{rail}</aside>
<main class="main-col" id="main">{main}</main>
</div>
<footer class="colophon">{colophon}</footer>
</div>
<script>{EDITORIAL_JS}</script>
</body>
</html>"""


def _order(groups: list[tuple[str, list[dict[str, Any]]]], edition: str) -> list[str]:
    """Return the ask codes of an issue in reading order."""
    flat = [story for _, rows in groups for story in rows]
    return [_code_parts(story.get("story_code"), index, edition)[1] for index, story in enumerate(flat, start=1)]


def render_morning_html(*, run_key: str, target_date: str, sections: list[dict[str, Any]],
                        stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
                        funnel_stats: dict[str, Any] | None, font_css: str,
                        translations_by_code: dict[str, dict[str, Any]] | None = None,
                        bot_username: str = "") -> str:
    """Render the morning briefing as a self-contained HTML document."""
    entries, loc = entries_by_id or {}, Loc(translations_by_code)
    issue = Issue(loc, "morning", run_key, bot_username)
    flat = [story for story in (stories or []) if isinstance(story, dict)]
    groups = [
        (_topic_of(section), _sort_follow_ups(section.get("items")))
        for section in sections or [] if isinstance(section, dict)]
    if not groups:
        groups = [(topic, _sort_follow_ups(rows)) for topic, rows in _group(flat).items() if rows]
    issue.order = _order(groups, "morning")
    blocks, index = [], 0
    for topic, items in groups:
        rendered = []
        for item in items:
            index += 1
            rendered.append(render_morning_story(item, entries, index, issue))
        if not rendered:
            rendered.append(f'<p class="empty-topic">{loc.ui("暂无隔夜新增", "No new overnight updates")}</p>')
        blocks.append(_section_block(loc, topic, rendered, loc.ui(f"{len(items)} 条", section_count_en(len(items)))))
    highlight_rows = flat or [dict(item, topic=topic) for topic, items in groups for item in items]
    return _document(
        issue=issue, target_date=target_date, main="".join(blocks), font_css=font_css, funnel_stats=funnel_stats,
        highlights=_highlights_html(highlight_rows, entries, "morning", loc),
        counts=[(topic, len(items)) for topic, items in groups],
        rail=_rail_html([group for group in groups if group[1]], "morning", loc))


def render_evening_html(*, run_key: str, target_date: str, stories: list[dict[str, Any]],
                        entries_by_id: dict[int, dict[str, Any]], funnel_stats: dict[str, Any] | None,
                        font_css: str, photos_by_code: dict[str, dict[str, Any]] | None = None,
                        translations_by_code: dict[str, dict[str, Any]] | None = None,
                        photo_captions_en: dict[str, str] | None = None, bot_username: str = "") -> str:
    """Render the evening dossier as a self-contained HTML document."""
    entries, loc = entries_by_id or {}, Loc(translations_by_code, photo_captions_en)
    photos = photos_by_code or {}
    flat = [story for story in (stories or []) if isinstance(story, dict)]
    groups = [(topic, _sort_follow_ups(rows)) for topic, rows in _group(flat).items() if rows]
    issue = Issue(loc, "evening", run_key, bot_username, _order(groups, "evening"))
    sections, index = [], 0
    for topic, rows in groups:
        rendered: list[str] = []
        briefs = 0
        for story in rows:
            index += 1
            if str(story.get("tier") or "deep") == "brief":
                briefs += 1
                if briefs == 1:
                    head = loc.ui("本板块简讯 · 未经联网复核", "Section Briefs · Unverified by Web Search")
                    rendered.append(f'<div class="brief-group-head">{head}</div>')
            ask = _code_parts(story.get("story_code"), index, "evening")[1]
            rendered.append(render_evening_story(story, entries, index, photos.get(ask), issue))
        deep = len(rows) - briefs
        sections.append(_section_block(
            loc, topic, rendered, loc.ui(f"{deep} 深度 · {briefs} 简讯", f"{deep} deep · {briefs} brief")))
    return _document(
        issue=issue, target_date=target_date, main="".join(sections), font_css=font_css, funnel_stats=funnel_stats,
        highlights=_highlights_html(flat, entries, "evening", loc),
        counts=[(topic, len(rows)) for topic, rows in groups], rail=_rail_html(groups, "evening", loc))
