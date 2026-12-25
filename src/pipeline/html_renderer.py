"""Deterministic offline HTML renderer for Intel Hub briefings (L4).

The LLM emits structured JSON only; every byte of HTML/CSS/SVG is generated
here. All interpolated strings pass through :func:`html.escape` and every link
passes through :func:`safe_http_url` (absolute http(s), non-empty netloc only).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from src.pipeline.html_blocks import (
    _as_int, _esc, _get, _render_figures, _render_positions, _render_primary,
    safe_http_url, source_label_from_url,
)
from src.pipeline.html_i18n import (
    TOPIC_LABELS_EN, Loc, format_en_masthead_date, format_prior_labels, section_count_en,
)
from src.pipeline.html_styles import EDITORIAL_CSS, EDITORIAL_JS

logger = logging.getLogger(__name__)

TOPIC_LABELS: dict[str, str] = {
    "headlines": "全球头条", "politics": "美英欧中政治",
    "finance": "金融与宏观", "tech_ai": "AI 与互联网"}
TOPIC_ORDER: tuple[str, ...] = ("headlines", "politics", "finance", "tech_ai")
_PARTS_SPLIT = re.compile(r"\n+")
_ZH_ONLY = Loc()
_PHOTO_URI_RE = re.compile(r"^data:image/webp;base64,[A-Za-z0-9+/=]+$")
_EMPTY_COMMUNITY = (
    "暂无显著社区讨论或独立分析师评论", "暂无显著社区讨论", "暂无独立分析师评论",
    "无法引用", "无法提炼")
_OPENER_PREFIXES = (
    "结论先行：", "结论先说：", "结论很重。", "结果很直接：", "结论很直接：",
    "结论先行:", "结论先说:", "结果很直接:", "结论很直接:", "关键是：", "关键是:")

def clean_ai_opener(text: str) -> str:
    """Strip formulaic LLM openers such as ``结论先行：`` from a paragraph."""
    cleaned = str(text or "").strip()
    changed = True
    while changed:
        changed = False
        for prefix in _OPENER_PREFIXES:
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix):].lstrip(" ：:，,。")
                changed = True
    return cleaned

def format_cn_masthead_date(uk_date: str, edition: str) -> str:
    """``2026-12-07`` + ``evening`` -> ``2026 年 12 月 7 日 · 晚报``."""
    raw = str(uk_date or "").strip()[:10]
    suffix = "晚报" if edition == "evening" else "晨报"
    try:
        year, month, day = (int(part) for part in raw.split("-"))
    except (TypeError, ValueError):
        return f"{raw} · {suffix}" if raw else suffix
    return f"{year} 年 {month} 月 {day} 日 · {suffix}"

def _topic_of(story: dict[str, Any]) -> str:
    topic = str(story.get("topic") or "headlines")
    return topic if topic in TOPIC_LABELS else "headlines"

def _blocks(story: dict[str, Any]) -> dict[str, Any]:
    """Normalise an ``EveningVisualBlocks`` model or dict into a plain dict."""
    raw = story.get("visual_blocks")
    if isinstance(raw, dict):
        return raw
    dump = getattr(raw, "model_dump", None)
    if not callable(dump):
        return {}
    try:
        data = dump()
    except Exception as exc:  # visual blocks must never fail the story
        logger.warning("Dropped visual blocks for story: %s", type(exc).__name__)
        return {}
    return data if isinstance(data, dict) else {}

def _follow_up_ref(story: dict[str, Any]) -> str:
    return str(story.get("follow_up_of") or "").strip()

def _is_ordinary_follow_up(story: dict[str, Any]) -> bool:
    return bool(_follow_up_ref(story)) and not bool(story.get("major_turn"))

def _sort_follow_ups(rows: Any) -> list[dict[str, Any]]:
    items = [row for row in rows or [] if isinstance(row, dict)]
    return sorted(items, key=_is_ordinary_follow_up)

def _follow_up_increment(story: dict[str, Any]) -> str:
    for key in ("brief", "facts_text", "headline"):
        text = str(story.get(key) or "").strip()
        if text:
            return text
    return ""

def _code_parts(code: Any, index: int, edition: str) -> tuple[str, str]:
    """Return ``(display "E01", ask "E1")`` for a story code."""
    letter, digits = ("M" if edition == "morning" else "E"), str(max(index, 1))
    match = re.fullmatch(r"([EM])(\d+)", str(code or "").strip().upper())
    if match:
        letter, digits = match.group(1), match.group(2)
    ask = f"{letter}{int(digits)}"
    return f"{letter}{int(digits):02d}", ask

def _score(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]) -> int:
    best = 0
    for entry_id in story.get("entry_ids") or []:
        try:
            row = entries_by_id.get(int(entry_id)) or {}
        except (TypeError, ValueError):
            continue
        try:
            best = max(best, int(row.get("importance_score") or 0))
        except (TypeError, ValueError):
            continue
    return best

def _ranked_highlights(stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
                       limit: int = 3) -> list[dict[str, Any]]:
    """Pick the top story per distinct topic, ranked by importance score."""
    scored = [(_score(s, entries_by_id), i, s) for i, s in enumerate(stories)]
    best_by_topic: dict[str, tuple[int, int, dict[str, Any]]] = {}
    for score, index, story in scored:
        topic = _topic_of(story)
        current = best_by_topic.get(topic)
        if current is None or (score, -index) > (current[0], -current[1]):
            best_by_topic[topic] = (score, index, story)
    picked = sorted(best_by_topic.values(), key=lambda item: (-item[0], item[1]))[:limit]
    if len(picked) < limit:
        chosen = {id(item[2]) for item in picked}
        extras = sorted((item for item in scored if id(item[2]) not in chosen),
                        key=lambda item: (-item[0], item[1]))
        picked.extend(extras[: limit - len(picked)])
    return [item[2] for item in picked[:limit]]

def _paragraph_html(text: Any, *, kicker: str | None = None) -> str:
    parts = [clean_ai_opener(part) for part in _PARTS_SPLIT.split(str(text or "")) if part.strip()]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    head = f'<h4 class="prose-kicker">{kicker}</h4>' if kicker else ""
    body = "".join(f"<p>{_esc(part)}</p>" for part in parts)
    return f'<div class="prose">{head}{body}</div>'

def _community_html(text: Any, head: str = "社区与专家声音", translated: bool = False) -> str:
    cleaned = clean_ai_opener(str(text or ""))
    if not translated and (len(cleaned) < 12 or any(s in cleaned for s in _EMPTY_COMMUNITY)):
        return ""
    parts = [part.strip() for part in _PARTS_SPLIT.split(cleaned) if part.strip()]
    if not parts:
        return ""
    quotes = "".join(f"<blockquote>{_esc(part)}</blockquote>" for part in parts)
    return f'<div class="ed-block comm-block"><h4 class="block-head">{head}</h4>{quotes}</div>'

def _source_pairs(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []

    def add(label: Any, url: Any) -> None:
        valid = safe_http_url(str(url or ""))
        if valid and all(existing != valid for _, existing in pairs):
            pairs.append((source_label_from_url(valid, str(label or "")), valid))

    for item in story.get("web_sources") or []:
        add(item.get("label"), item.get("url")) if isinstance(item, dict) else add("来源", item)
    for link in story.get("links") or []:
        if isinstance(link, (list, tuple)) and len(link) == 2:
            add(link[0], link[1])
    if not pairs:
        for entry_id in (story.get("entry_ids") or [])[:3]:
            try:
                row = entries_by_id.get(int(entry_id)) or {}
            except (TypeError, ValueError):
                continue
            source_type = str(row.get("source_type") or "").lower()
            add("HN" if source_type == "hn" else ("Reddit" if source_type == "reddit" else "来源"),
                row.get("url"))
    return pairs[:3]

def _footer(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], ask: str, loc: Loc) -> str:
    pairs = _source_pairs(story, entries_by_id)
    meta = f"<span>{loc.ui('来源：', 'Sources: ')}{' · '.join(loc.link(label, url) for label, url in pairs)}</span>" if pairs else ""
    return (f'<footer class="story-foot"><div class="foot-meta">{meta}</div>'
            f'<button type="button" class="ask-inline" data-cmd="/ask {ask}">/ask {ask}</button></footer>')

def _kicker(loc: Loc, display: str, ask: str, topic: str, upgraded: bool = False, is_brief: bool = False,
            major_turn: bool = False, prior_ref: str = "") -> str:
    flag = f'<span class="kicker-flag">{loc.ui("· 早报追踪", "· Morning Follow-up")}</span>' if upgraded else ""
    brief_flag = f'<span class="kicker-brief">{loc.ui("简讯", "Brief")}</span>' if is_brief else ""
    major_flag = ""
    if major_turn:
        prior_zh, prior_en = format_prior_labels(prior_ref)
        prior_html = (f'<span class="kicker-prior">{loc.ui(f"前情 {prior_zh}", f"Prior {prior_en}")}</span>'
                      if prior_zh else "")
        major_flag = (f'<span class="kicker-flag kicker-major">'
                      f'{loc.ui("跟进 · 重大进展", "Follow-up · Major development")}</span>{prior_html}')
    if loc.failed(ask):
        flag, brief_flag, major_flag = (
            loc.story_body(ask, part) for part in (flag, brief_flag, major_flag))
    return (f'<div class="kicker"><button type="button" class="code-tap" data-cmd="/ask {ask}"'
            f'{loc.attr("title", f"点击复制 /ask {ask}", f"Copy /ask {ask}")}>{display}</button>'
            f'<span class="kicker-topic">{_topic_label(loc, topic)}</span>{brief_flag}{flag}{major_flag}</div>'
            f'{loc.fallback_note(ask)}')

def _topic_label(loc: Loc, topic: str) -> str:
    return loc.ui(TOPIC_LABELS.get(topic, topic), TOPIC_LABELS_EN.get(topic, topic))

def _render_story_photo(photo: Any, loc: Loc = _ZH_ONLY, ask: str = "") -> str:
    """Render a validated inline WebP figure, rejecting every other URI scheme."""
    if not isinstance(photo, dict):
        return ""
    data_uri = str(photo.get("data_uri") or "")
    width, height = _as_int(photo.get("width")), _as_int(photo.get("height"))
    if not _PHOTO_URI_RE.match(data_uri) or not (1 <= width <= 2000 and 1 <= height <= 2000):
        return ""
    return (f'<figure class="story-photo"><img src="{data_uri}" width="{width}" height="{height}" '
            f'decoding="async"{loc.alt(ask, photo.get("alt") or photo.get("caption"))}>'
            f'{loc.figcaption(ask, photo.get("caption"), photo.get("credit"))}</figure>')

def _render_follow_up_line(story: dict[str, Any], ask: str, key: str,
                           entries_by_id: dict[int, dict[str, Any]], loc: Loc) -> str:
    """One-line ordinary follow-up: increment only, then the prior story reference."""
    prior_zh, prior_en = format_prior_labels(_follow_up_ref(story))
    prior_html = (f'<span class="follow-up-prior"> · {loc.ui(f"前情 {prior_zh}", f"Prior {prior_en}")}</span>'
                  if prior_zh else "")
    line = (f'<div class="kicker follow-up-line"><span class="kicker-flag">'
            f'{loc.ui("↻ 跟进", "↻ Follow-up")}</span> '
            f'<button type="button" class="code-tap" data-cmd="/ask {ask}"'
            f'{loc.attr("title", f"点击复制 /ask {ask}", f"Copy /ask {ask}")}>[{_esc(ask)}]</button> '
            f'<span class="follow-up-inc">{loc.field(ask, key, _follow_up_increment(story))}</span>'
            f'{prior_html}</div>')
    return "".join(part for part in (
        f'<article class="story follow-up-story" id="story-{ask}">',
        line, _footer(story, entries_by_id, ask, loc), "</article>") if part)

def _render_brief_evening_story(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]],
                                index: int, loc: Loc) -> str:
    display, ask = _code_parts(story.get("story_code"), index, "evening")
    body = (f'<h3>{loc.field(ask, "headline", story.get("headline"))}</h3>'
            + loc.prose(ask, "facts_text", story.get("facts_text"), lambda text, _: _paragraph_html(text)))
    parts = [
        f'<article class="story brief-story" id="story-{ask}">',
        _kicker(loc, display, ask, _topic_of(story), bool(story.get("upgraded_from_morning")), is_brief=True,
                major_turn=bool(story.get("major_turn")), prior_ref=_follow_up_ref(story)),
        loc.story_body(ask, body),
        _footer(story, entries_by_id, ask, loc),
        "</article>",
    ]
    return "".join(part for part in parts if part)

def _render_evening_story(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], index: int,
                          photo: dict[str, Any] | None, loc: Loc) -> str:
    if _is_ordinary_follow_up(story):
        return _render_follow_up_line(story, _code_parts(story.get("story_code"), index, "evening")[1],
                                      "facts_text", entries_by_id, loc)
    if str(story.get("tier") or "deep") == "brief":
        return _render_brief_evening_story(story, entries_by_id, index, loc)
    display, ask = _code_parts(story.get("story_code"), index, "evening")
    blocks, en, bi = _blocks(story), loc.visual(ask), loc.bilingual

    def prose(key: str, zh_label: str, en_label: str) -> str:
        return loc.prose(ask, key, story.get(key),
                         lambda text, lang: _paragraph_html(text, kicker=loc.label(lang, zh_label, en_label)))
    deck = clean_ai_opener(str(_get(blocks, "deck") or story.get("deck") or ""))
    body = [
        f'<h3>{loc.field(ask, "headline", story.get("headline"))}</h3>',
        loc.deck(ask, deck),
        _render_story_photo(photo, loc, ask),
        _render_figures(blocks, en, bi),
        prose("facts_text", "核实事实", "Verified Facts"),
        _render_primary(blocks, en, bi),
        _render_positions(_get(blocks, "positions"), en.get("positions"), bi),
        prose("perspectives_text", "深层立场与冲突", "Perspectives & Friction"),
        loc.prose(ask, "community_text", story.get("community_text"), lambda text, lang: _community_html(
            text, loc.label(lang, "社区与专家声音", "Community & Experts"), translated=lang == "en")),
    ]
    parts = [
        f'<article class="story" id="story-{ask}">',
        _kicker(loc, display, ask, _topic_of(story), bool(story.get("upgraded_from_morning")),
                major_turn=bool(story.get("major_turn")), prior_ref=_follow_up_ref(story)),
        loc.story_body(ask, "".join(body)),
        _footer(story, entries_by_id, ask, loc),
        "</article>",
    ]
    return "".join(part for part in parts if part)

def _render_morning_story(item: dict[str, Any], topic: str,
                          entries_by_id: dict[int, dict[str, Any]], index: int, loc: Loc) -> str:
    display, ask = _code_parts(item.get("story_code"), index, "morning")
    if _is_ordinary_follow_up(item):
        return _render_follow_up_line(item, ask, "brief", entries_by_id, loc)
    body = (f'<h3>{loc.field(ask, "headline", item.get("headline"))}</h3>'
            + loc.prose(ask, "brief", item.get("brief"), lambda text, _: _paragraph_html(text)))
    return "".join(part for part in (
        f'<article class="story morning-story" id="story-{ask}">',
        _kicker(loc, display, ask, topic, major_turn=bool(item.get("major_turn")),
                prior_ref=_follow_up_ref(item)),
        loc.story_body(ask, body),
        _footer(item, entries_by_id, ask, loc),
        "</article>") if part)

def _section_block(loc: Loc, topic: str, story_html: list[str], count_html: str) -> str:
    return (f'<section class="topic-sec" id="sec-{topic}"><div class="sec-head">'
            f'<h2>{_topic_label(loc, topic)}</h2><span>{count_html}</span></div>'
            f"{''.join(story_html)}</section>")

def _group(stories: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {topic: [] for topic in TOPIC_ORDER}
    for story in stories:
        if isinstance(story, dict):
            grouped[_topic_of(story)].append(story)
    return grouped

def _highlights_html(stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
                     edition: str, loc: Loc) -> str:
    pool = [s for s in stories if isinstance(s, dict)
            and not _is_ordinary_follow_up(s)
            and not (edition == "evening" and str(s.get("tier") or "deep") == "brief")]
    picked = _ranked_highlights(pool, entries_by_id)
    if not picked:
        return ""
    zh, en = ("今晚主事", "Tonight's Leads") if edition == "evening" else ("今晨先读", "Top Reads")
    rows = []
    for index, story in enumerate(picked, start=1):
        display, ask = _code_parts(story.get("story_code"), index, edition)
        rows.append(f'<li><a href="#story-{ask}"><span class="lead-no">{display}</span>'
                    f'<span>{loc.field(ask, "headline", story.get("headline"))}</span></a></li>')
    return (f'<section class="brief-lead"{loc.attr("aria-label", zh, en)}><p class="lead-kicker">{loc.ui(zh, en)}</p>'
            f'<ol class="lead-list">{"".join(rows)}</ol></section>')

def _nav_html(counts: list[tuple[str, int]], loc: Loc) -> str:
    links = "".join(f'<a href="#sec-{topic}">{_topic_label(loc, topic)}'
                    f'<span class="j-cnt">{count}</span></a>' for topic, count in counts)
    return f'<nav class="jump-line"{loc.attr("aria-label", "板块跳转", "Sections")}>{links}</nav>'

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
    return "".join(blocks)

def _document(*, loc: Loc, edition: str, target_date: str, sub_parts: str, highlights: str,
              nav: str, rail: str, main: str, colophon: str, font_css: str) -> str:
    zh, en, en_brand = (("深度晚报", "Evening Dossier", "EVENING DOSSIER") if edition == "evening"
                        else ("晨报速览", "Morning Brief", "MORNING BRIEF"))
    title = f"Intel Hub {zh} · {target_date}"
    brand = loc.ui(f"INTEL HUB · {zh}", f"INTEL HUB · {en_brand}")
    date_label = loc.ui(format_cn_masthead_date(target_date, edition), format_en_masthead_date(target_date, edition))
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light" data-accent="oxblood" data-font="sm"{loc.html_attrs(title, f"Intel Hub {en} · {target_date}")}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{_esc(title)}</title>
<style>{font_css}
{EDITORIAL_CSS}</style>
</head>
<body>
<div class="read-progress" id="read-progress" aria-hidden="true"></div>
<div class="shell">
<header class="mast">
  <div class="mast-bar">
    <span class="mast-brand">{brand}</span>
    <div class="mast-tools" role="group"{loc.attr("aria-label", "阅读设置", "Reading settings")}>
      <button type="button" class="tool-btn" id="btn-accent"{loc.attr("title", "切换主强调色（朱砂 / 墨蓝）", "Switch accent colour")}>{loc.ui("墨蓝", "Navy")}</button>
      <span class="tool-sep">/</span>
      <button type="button" class="tool-btn" id="btn-font"{loc.attr("title", "切换字号", "Change text size")}>{loc.ui("字·小", "A-")}</button>
      <span class="tool-sep">/</span>
      <button type="button" class="tool-btn" id="btn-theme"{loc.attr("title", "切换暖纸白 / 夜间", "Switch light / dark")}>{loc.ui("夜间", "Dark")}</button>{loc.lang_button()}
    </div>
  </div>
  <h1 class="mast-title">{date_label}</h1>
  <div class="mast-sub">{sub_parts}</div>
</header>
{highlights}
{nav}
<div class="layout-grid">
<aside class="rail-nav"{loc.attr("aria-label", "本期目录", "In this issue")}>{rail}</aside>
<main class="main-col">{main}</main>
</div>
<footer class="colophon">{colophon}</footer>
</div>
<script>{EDITORIAL_JS}</script>
</body>
</html>"""

def render_morning_html(*, run_key: str, target_date: str, sections: list[dict[str, Any]],
                        stories: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]],
                        funnel_stats: dict[str, Any] | None, font_css: str,
                        translations_by_code: dict[str, dict[str, Any]] | None = None) -> str:
    """Render the 07:15 UK morning briefing as a self-contained HTML document."""
    entries, loc = entries_by_id or {}, Loc(translations_by_code)
    grouped: list[tuple[str, list[dict[str, Any]], str, list[str]]] = []
    index = 0
    for section in sections or []:
        if not isinstance(section, dict):
            continue
        topic = _topic_of(section)
        items = _sort_follow_ups(section.get("items"))
        rendered = []
        for item in items:
            index += 1
            rendered.append(_render_morning_story(item, topic, entries, index, loc))
        if not rendered:
            rendered.append(f'<p class="empty-topic">{loc.ui("暂无隔夜新增", "No new overnight updates")}</p>')
        grouped.append((topic, items, str(section.get("overview") or ""), rendered))
    flat = [story for story in (stories or []) if isinstance(story, dict)]
    if not grouped and flat:
        for topic, rows in _group(flat).items():
            rows = _sort_follow_ups(rows)
            if not rows:
                continue
            rendered = []
            for row in rows:
                index += 1
                rendered.append(_render_morning_story(row, topic, entries, index, loc))
            grouped.append((topic, rows, "", rendered))
    highlight_rows = flat or [dict(item, topic=topic) for topic, items, _, _ in grouped for item in items]
    counts = [(topic, len(items)) for topic, items, _, _ in grouped]
    nav_groups = [(topic, rows) for topic, rows, _, _ in grouped if rows]
    main = "".join(_section_block(loc, topic, rendered,
                                  loc.ui(f"{len(items)} 条", section_count_en(len(items))))
                   for topic, items, _, rendered in grouped)
    total = sum(count for _, count in counts)
    sub_parts = "<span>07:15 UK</span>"
    return _document(
        loc=loc, edition="morning", target_date=target_date, sub_parts=sub_parts,
        highlights=_highlights_html(highlight_rows, entries, "morning", loc), nav=_nav_html(counts, loc),
        rail=_rail_html(nav_groups, "morning", loc), main=main,
        colophon=loc.colophon(run_key, funnel_stats, total), font_css=font_css)

def render_evening_html(*, run_key: str, target_date: str, stories: list[dict[str, Any]],
                        entries_by_id: dict[int, dict[str, Any]], funnel_stats: dict[str, Any] | None,
                        font_css: str, photos_by_code: dict[str, dict[str, Any]] | None = None,
                        translations_by_code: dict[str, dict[str, Any]] | None = None,
                        photo_captions_en: dict[str, str] | None = None) -> str:
    """Render the 20:00 UK evening dossier as a self-contained HTML document."""
    entries, loc = entries_by_id or {}, Loc(translations_by_code, photo_captions_en)
    photos = photos_by_code or {}
    flat = [story for story in (stories or []) if isinstance(story, dict)]
    grouped = [(topic, _sort_follow_ups(rows)) for topic, rows in _group(flat).items() if rows]
    sections, total, index = [], 0, 1
    for topic, rows in grouped:
        rendered = []
        brief_head_inserted = False
        for story in rows:
            ask = _code_parts(story.get("story_code"), index, "evening")[1]
            if str(story.get("tier") or "deep") == "brief" and not brief_head_inserted:
                head = loc.ui("本板块简讯 · 未经联网复核", "Section Briefs · Unverified by Web Search")
                rendered.append(f'<div class="brief-group-head">{head}</div>')
                brief_head_inserted = True
            rendered.append(_render_evening_story(story, entries, index, photos.get(ask), loc))
            index += 1
        deep_n = sum(1 for s in rows if str(s.get("tier") or "deep") != "brief")
        brief_n = len(rows) - deep_n
        count_html = loc.ui(f"{deep_n} 深度 · {brief_n} 简讯", f"{deep_n} deep · {brief_n} brief")
        sections.append(_section_block(loc, topic, rendered, count_html))
        total += len(rows)
    counts = [(topic, len(rows)) for topic, rows in grouped]
    sub_parts = "<span>20:00 UK</span>"
    return _document(
        loc=loc, edition="evening", target_date=target_date, sub_parts=sub_parts,
        highlights=_highlights_html(flat, entries, "evening", loc), nav=_nav_html(counts, loc),
        rail=_rail_html(grouped, "evening", loc), main="".join(sections),
        colophon=loc.colophon(run_key, funnel_stats, total), font_css=font_css)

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

def render_concise_telegram_chunks(*, edition: str, target_date: str, stories: list[dict[str, Any]],
                                   degraded_topics: Sequence[str] = ()) -> list[str]:
    """Build the concise Telegram index message (auto-splitting at 3800 chars)."""
    label = "晨报速览" if edition == "morning" else "深度晚报"
    when = "07:15 UK" if edition == "morning" else "20:00 UK"
    header = f"<b>Intel Hub {label} · {_esc(target_date)} ({when})</b>"
    blocks: list[str] = []
    if degraded_topics:
        names = "、".join(_esc(TOPIC_LABELS.get(topic, topic)) for topic in degraded_topics)
        blocks.append(f"<i>⚠️ 以下板块为降级摘要：{names}</i>")
    grouped = _group([story for story in (stories or []) if isinstance(story, dict)])
    for topic in TOPIC_ORDER:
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
