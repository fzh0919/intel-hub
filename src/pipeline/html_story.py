"""Renders one story of the HTML edition: a short view that opens into the full text (L4).

All interpolated strings pass through :func:`html.escape` and every link through :func:`safe_http_url`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from src.common.text_norm import first_sentence
from src.common.topics import ACTIVE_TOPICS, TOPIC_FALLBACK
from src.pipeline.evidence import evidence_labels
from src.pipeline.html_blocks import (
    _as_int, _esc, _get, _render_figures, _render_positions, _render_primary,
    safe_http_url, source_label_from_url,
)
from src.pipeline.html_i18n import Loc, format_prior_labels

logger = logging.getLogger(__name__)

_PARTS_SPLIT = re.compile(r"\n+")
_ZH_ONLY = Loc()
_CHARS_PER_MINUTE = 450
_LEAD_CHARS = 110
_FOLD_FROM_CHARS = 60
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
    topic = str(story.get("topic") or TOPIC_FALLBACK)
    return topic if topic in ACTIVE_TOPICS else TOPIC_FALLBACK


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


def _group(stories: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {topic: [] for topic in ACTIVE_TOPICS}
    for story in stories:
        if isinstance(story, dict):
            grouped[_topic_of(story)].append(story)
    return grouped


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


@dataclass(slots=True)
class Issue:
    """What every story needs to know about the issue it belongs to."""

    loc: Loc
    edition: str
    run_key: str = ""
    bot_username: str = ""
    order: list[str] = field(default_factory=list)

    def neighbours(self, ask: str) -> tuple[str, str]:
        """Return the codes before and after a story; empty at either end."""
        if ask not in self.order:
            return "", ""
        index = self.order.index(ask)
        return (self.order[index - 1] if index else ""), (self.order[index + 1] if index + 1 < len(self.order) else "")

    def bot_link(self, payload: str) -> str:
        """Return a link that opens the bot on something, or an empty string when the bot is unknown."""
        return f"https://t.me/{self.bot_username}?start={payload}" if self.bot_username and self.run_key else ""


def _steps(issue: Issue, ask: str) -> str:
    before, after = issue.neighbours(ask)
    links = [
        f'<a href="#story-{code}">{label}</a>' for code, label in (
            (before, issue.loc.ui("‹ 上一条", "‹ Previous")), (after, issue.loc.ui("下一条 ›", "Next ›"))) if code]
    return f'<nav class="story-steps"{issue.loc.attr("aria-label", "前后故事", "Nearby stories")}>{"".join(links)}</nav>'


def _footer(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], ask: str, issue: Issue) -> str:
    loc = issue.loc
    pairs = _source_pairs(story, entries_by_id)
    meta = f"<span>{loc.ui('来源：', 'Sources: ')}{' · '.join(loc.link(label, url) for label, url in pairs)}</span>" if pairs else ""
    link = issue.bot_link(f"{issue.run_key}_{ask}")
    chat = (f'<a class="ask-link" href="{_esc(link)}" target="_blank" rel="noopener noreferrer">'
            f'{loc.ui("在 Telegram 追问", "Ask in Telegram")}</a>' if link else "")
    command = f"/ask {issue.run_key[:10]} {ask}".replace("  ", " ")
    copy = (f'<button type="button" class="ask-copy" data-cmd="{_esc(command)}"'
            f'{loc.attr("title", f"复制 {command}", f"Copy {command}")}>'
            f'{loc.ui("复制指令", "Copy command") if link else f"/ask {ask}"}</button>')
    return (f'<footer class="story-foot"><div class="foot-meta">{meta}</div>'
            f'<div class="foot-actions">{chat}{copy}{_steps(issue, ask)}</div></footer>')


def _kicker(issue: Issue, story: dict[str, Any], display: str, ask: str, *, is_brief: bool = False) -> str:
    """The line above a headline: number, kind, evidence and why it is here."""
    loc = issue.loc

    def _flag(css: str, zh: str, en: str) -> str:
        return f'<span class="{css}">{loc.ui(zh, en)}</span>'

    flags = [_flag("kicker-brief", "简讯", "Brief")] if is_brief else []
    if story.get("upgraded_from_morning"):
        flags.append(_flag("kicker-flag", "早报追踪", "Morning Follow-up"))
    if story.get("major_turn"):
        flags.append(_flag("kicker-flag kicker-major", "跟进 · 重大进展", "Follow-up · Major development"))
        prior_zh, prior_en = format_prior_labels(_follow_up_ref(story))
        if prior_zh:
            flags.append(_flag("kicker-prior", f"前情 {prior_zh}", f"Prior {prior_en}"))
    evidence = evidence_labels(story)
    if evidence[0]:
        flags.append(_flag("kicker-brief kicker-evidence", *evidence))
    followed = (story.get("enrichment_stats") or {}).get("followed")
    if followed:
        flags.append(_flag("kicker-flag kicker-followed", f"★ 因为你关注{followed}", "★ You follow this"))
    if loc.failed(ask):
        flags = [loc.story_body(ask, flag) for flag in flags]
    return f'<div class="kicker"><span class="code">{display}</span>{"".join(flags)}</div>{loc.fallback_note(ask)}'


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


def _fold(loc: Loc, inner: str, *texts: Any) -> str:
    """Hide a story's body behind a line that says how long it takes to read."""
    minutes = max(1, round(sum(len(str(text or "")) for text in texts) / _CHARS_PER_MINUTE))
    more = loc.ui(f"展开全文 · 约 {minutes} 分钟", f"Read the full story · {minutes} min")
    return (f'<details class="more"><summary><span class="more-open">{more}</span>'
            f'<span class="more-close">{loc.ui("收起", "Show less")}</span></summary>{inner}</details>')


def _short_story(issue: Issue, story: dict[str, Any], ask: str, key: str) -> str:
    """A headline with one text; a long text opens from its first sentence."""
    loc, text = issue.loc, str(story.get(key) or "")
    body = loc.prose(ask, key, text, lambda value, _: _paragraph_html(value))
    lead = first_sentence(clean_ai_opener(text), _LEAD_CHARS)
    if len(text) - len(lead) >= _FOLD_FROM_CHARS:
        body = loc.lead(ask, key, lead) + _fold(loc, body, text)
    return f'<h3>{loc.field(ask, "headline", story.get("headline"))}</h3>{body}'


def _render_follow_up_line(story: dict[str, Any], ask: str, key: str,
                           entries_by_id: dict[int, dict[str, Any]], issue: Issue) -> str:
    """One-line ordinary follow-up: increment only, then the prior story reference."""
    loc = issue.loc
    prior_zh, prior_en = format_prior_labels(_follow_up_ref(story))
    prior_html = (f'<span class="follow-up-prior"> · {loc.ui(f"前情 {prior_zh}", f"Prior {prior_en}")}</span>'
                  if prior_zh else "")
    line = (f'<div class="kicker follow-up-line"><span class="kicker-flag">'
            f'{loc.ui("↻ 跟进", "↻ Follow-up")}</span> <span class="code">[{_esc(ask)}]</span> '
            f'<span class="follow-up-inc">{loc.field(ask, key, _follow_up_increment(story))}</span>'
            f'{prior_html}</div>')
    return (f'<article class="story follow-up-story" id="story-{ask}">'
            f"{line}{_footer(story, entries_by_id, ask, issue)}</article>")


def _article(issue: Issue, story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], *, index: int,
             css: str, body: str, is_brief: bool = False) -> str:
    display, ask = _code_parts(story.get("story_code"), index, issue.edition)
    return (f'<article class="{css}" id="story-{ask}">{_kicker(issue, story, display, ask, is_brief=is_brief)}'
            f"{issue.loc.story_body(ask, body)}{_footer(story, entries_by_id, ask, issue)}</article>")


def _deep_body(issue: Issue, story: dict[str, Any], ask: str, photo: dict[str, Any] | None) -> str:
    """Headline, standfirst and figures; the rest opens on demand."""
    loc = issue.loc
    blocks, en, bi = _blocks(story), loc.visual(ask), loc.bilingual

    def prose(key: str, zh_label: str, en_label: str) -> str:
        return loc.prose(ask, key, story.get(key),
                         lambda text, lang: _paragraph_html(text, kicker=loc.label(lang, zh_label, en_label)))
    deck = clean_ai_opener(str(_get(blocks, "deck") or story.get("deck") or ""))
    lead = loc.deck(ask, deck) if deck else loc.lead(
        ask, "facts_text", first_sentence(clean_ai_opener(str(story.get("facts_text") or "")), _LEAD_CHARS))
    full = "".join([
        _render_story_photo(photo, loc, ask),
        prose("facts_text", "事实", "Facts"),
        _render_primary(blocks, en, bi),
        _render_positions(_get(blocks, "positions"), en.get("positions"), bi),
        prose("perspectives_text", "深层立场与冲突", "Perspectives & Friction"),
        loc.prose(ask, "community_text", story.get("community_text"), lambda text, lang: _community_html(
            text, loc.label(lang, "社区与专家声音", "Community & Experts"), translated=lang == "en")),
    ])
    texts = (story.get("facts_text"), story.get("perspectives_text"), story.get("community_text"))
    return (f'<h3>{loc.field(ask, "headline", story.get("headline"))}</h3>{lead}'
            f"{_render_figures(blocks, en, bi)}{_fold(loc, full, *texts) if full else ''}")


def render_evening_story(story: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], index: int,
                         photo: dict[str, Any] | None, issue: Issue) -> str:
    """Render one evening story as a deep dossier, a brief or a one-line follow-up."""
    ask = _code_parts(story.get("story_code"), index, "evening")[1]
    if _is_ordinary_follow_up(story):
        return _render_follow_up_line(story, ask, "facts_text", entries_by_id, issue)
    if str(story.get("tier") or "deep") == "brief":
        return _article(issue, story, entries_by_id, index=index, css="story brief-story", is_brief=True,
                        body=_short_story(issue, story, ask, "facts_text"))
    return _article(issue, story, entries_by_id, index=index, css="story", body=_deep_body(issue, story, ask, photo))


def render_morning_story(
    item: dict[str, Any], entries_by_id: dict[int, dict[str, Any]], index: int, issue: Issue
) -> str:
    """Render one morning story or a one-line follow-up."""
    ask = _code_parts(item.get("story_code"), index, "morning")[1]
    if _is_ordinary_follow_up(item):
        return _render_follow_up_line(item, ask, "brief", entries_by_id, issue)
    key = "brief" if item.get("brief") else "facts_text"
    return _article(issue, item, entries_by_id, index=index, css="story morning-story",
                    body=_short_story(issue, item, ask, key))
