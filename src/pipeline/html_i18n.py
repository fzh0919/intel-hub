"""ZH/EN Dual-DOM helpers and UI chrome strings for offline HTML briefings (L4).

With no translations every helper emits exactly the pure-Chinese markup, so an
untranslated issue carries no language markup at all.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from datetime import date
from typing import Any

from src.pipeline.html_blocks import _as_int, _esc, _link, bi_block, source_label_from_url

LANG_ICON_SVG = (
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">'
    '<circle cx="8" cy="8" r="6.5"/><ellipse cx="8" cy="8" rx="3" ry="6.5"/>'
    '<path d="M1.5 8h13"/></svg>'
)
_MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PRIOR_REF_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(am|pm):([EMem]\d+)$")
_FALLBACK_NOTE = ('<p class="lang-en lang-fallback-note">Translation unavailable for this story. '
                  'Switch to Chinese to read the original, or open the source links below.</p>')
_SOURCE_NAMES_EN = {"财新": "Caixin", "来源": "Source"}
_RAIL_MAX = {"zh": 18, "en": 32}
_CAPTION_MAX = 110


def bi_span(zh: Any, en: Any) -> str:
    # Not stripped: chrome prefixes such as "Photo: " keep their trailing space.
    return (f'<span class="lang-zh">{html.escape(str(zh), quote=True)}</span>'
            f'<span class="lang-en">{html.escape(str(en), quote=True)}</span>')


def bi_text(zh: Any, en: Any, bilingual: bool) -> str:
    return bi_span(zh, en) if bilingual else html.escape(str(zh), quote=True)


def format_prior_labels(ref: str) -> tuple[str, str]:
    """Return ``(zh, en)`` labels like ``("12-18 晚 E6", "12-18 pm E6")``; invalid -> ``("", "")``."""
    match = _PRIOR_REF_RE.fullmatch(str(ref or "").strip())
    if not match:
        return "", ""
    year, month, day, edition, code = match.groups()
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return "", ""
    zh, en = ("早", "am") if edition == "am" else ("晚", "pm")
    return f"{month}-{day} {zh} {code.upper()}", f"{month}-{day} {en} {code.upper()}"


def format_en_masthead_date(uk_date: str, edition: str) -> str:
    """``2026-12-16`` + ``evening`` -> ``16 Dec 2026 · Evening``."""
    raw = str(uk_date or "").strip()[:10]
    suffix = "Evening" if edition == "evening" else "Morning"
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return f"{raw} · {suffix}" if raw else suffix
    return f"{day.day} {_MONTHS_EN[day.month - 1]} {day.year} · {suffix}"


def section_count_en(count: int) -> str:
    return f"{count} story" if count == 1 else f"{count} stories"


def rail_short(text: str, is_en: bool) -> str:
    limit = _RAIL_MAX["en" if is_en else "zh"]
    if len(text) <= limit:
        return text
    head = text[:limit]
    if is_en and " " in head[limit // 2:]:  # prefer a word boundary unless it cuts too much
        head = head[: head.rfind(" ")].rstrip()
    return head + "…"


_ZH_MAGNITUDE_CHARS = frozenset("百千万亿兆")
_ZH_FACTORS = {"十": 1e1, "百": 1e2, "千": 1e3, "万": 1e4, "亿": 1e8, "兆": 1e12}
_EN_FACTORS = {
    "hundred": 1e2, "thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12,
    "k": 1e3, "m": 1e6, "mn": 1e6, "b": 1e9, "bn": 1e9, "t": 1e12, "tn": 1e12, "trn": 1e12,
}
_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
_ZH_NUMBER_RE = re.compile(_NUMBER + r"\s*([十百千万亿兆]*)")
_EN_NUMBER_RE = re.compile(
    _NUMBER + r"((?:[\s-]*(?:hundred|thousand|million|billion|trillion|trn|bn|mn|tn|[kmbt])(?![a-z]))*)",
    re.IGNORECASE)
_EN_WORD_RE = re.compile(r"hundred|thousand|million|billion|trillion|trn|bn|mn|tn|[kmbt]", re.IGNORECASE)


def _magnitudes(text: str, *, english: bool) -> list[float]:
    if not english:
        for percent in ("百分点", "百分比", "百分之"):  # 百 here is not a multiplier
            text = text.replace(percent, "")
    values = []
    for match in (_EN_NUMBER_RE if english else _ZH_NUMBER_RE).finditer(text):
        value = float(match.group(1).replace(",", ""))
        words = _EN_WORD_RE.findall(match.group(2)) if english else list(match.group(2))
        for word in words:
            value *= _EN_FACTORS[word.lower()] if english else _ZH_FACTORS[word]
        values.append(value)
    return values


def _is_negative(text: str) -> bool:
    return text.strip()[:1] in {"-", "−"}


def magnitude_matches(zh: str, en: str) -> bool:
    """True when every number in ``en`` equals its ``zh`` counterpart within 2%."""
    source, target = _magnitudes(zh, english=False), _magnitudes(en, english=True)
    if not source or len(source) != len(target) or _is_negative(zh) != _is_negative(en):
        return False
    return all(abs(a - b) <= 0.02 * abs(a) for a, b in zip(source, target))


def has_zh_magnitude(*texts: str) -> bool:
    return any(ch in _ZH_MAGNITUDE_CHARS for text in texts for ch in text)


# Han ideographs plus the Chinese punctuation that only appears in untranslated text.
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3001\u3002\u300a-\u3011\uff01\uff08\uff09\uff0c\uff1a\uff1b\uff1f]")


def contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(str(text or "")))


def sanitize_caption_en(caption: str, *, is_file_photo: bool) -> str:
    words = [w for w in str(caption or "").split() if not w.lower().startswith(("http://", "https://", "www."))]
    text = " ".join("".join(ch for ch in " ".join(words) if ch not in "<>`").split())
    if text and is_file_photo and not text.startswith("File photo:"):
        text = f"File photo: {text}"
    return text[:_CAPTION_MAX].strip()


def source_label_en(label: str, url: str) -> str:
    """English name for a source link; a Chinese label falls back to the publisher behind the URL."""
    if not contains_cjk(label):
        return label
    for candidate in (label, source_label_from_url(url)):
        english = _SOURCE_NAMES_EN.get(candidate, candidate)
        if not contains_cjk(english):
            return english
    return "Source"


def zh_only(inner_html: str, tag: str = "span") -> str:
    return f'<{tag} class="lang-zh">{inner_html}</{tag}>' if inner_html else ""


_EN_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s")


class Loc:
    """Per-issue language context: translations keyed by story code (``E1`` / ``M1``)."""

    def __init__(self, translations: dict[str, dict[str, Any]] | None = None,
                 photo_captions_en: dict[str, str] | None = None) -> None:
        self.tr = translations or {}
        self.captions = photo_captions_en or {}
        self.bilingual = bool(self.tr)

    def ui(self, zh: str, en: str) -> str:
        return bi_text(zh, en, self.bilingual)

    @staticmethod
    def label(lang: str, zh: str, en: str) -> str:
        """Chrome label for one rendering pass (``zh`` or ``en``)."""
        return html.escape(en if lang == "en" else zh, quote=True)

    def failed(self, ask: str) -> bool:
        return self.bilingual and ask not in self.tr

    def story_body(self, ask: str, inner_html: str) -> str:
        """An untranslated story keeps only its kicker, note and footer in the English view."""
        return zh_only(inner_html, "div") if self.failed(ask) else inner_html

    def link(self, label: str, url: str) -> str:
        english = source_label_en(label, url) if self.bilingual else label
        if english == label:
            return _link(label, url)
        return (f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">'
                f"{bi_span(label, english)}</a>")

    def attr(self, name: str, zh: str, en: str) -> str:
        out = f' {name}="{_esc(zh)}"'
        if self.bilingual:
            out += f' data-i18n-{name}-zh="{_esc(zh)}" data-i18n-{name}-en="{_esc(en)}"'
        return out

    def visual(self, ask: str) -> dict[str, Any]:
        return (self.tr.get(ask) or {}).get("visual_blocks") or {}

    def field(self, ask: str, key: str, zh: Any) -> str:
        en = (self.tr.get(ask) or {}).get(key)
        if en:
            return bi_span(str(zh or "").strip(), en)
        return zh_only(_esc(zh)) if self.bilingual else _esc(zh)

    def prose(self, ask: str, key: str, zh: Any, render: Callable[[Any, str], str]) -> str:
        en = (self.tr.get(ask) or {}).get(key)
        zh_html = render(zh, "zh")
        return bi_block(zh_html, render(en, "en") if en and zh_html else "", self.bilingual)

    def deck(self, ask: str, zh: str) -> str:
        if not zh:
            return ""
        zh_html = f'<p class="deck">{_esc(zh)}</p>'
        en = self.visual(ask).get("deck")
        return bi_block(zh_html, f'<p class="deck">{_esc(en)}</p>' if en else "", self.bilingual)

    def first(self, ask: str, key: str, zh: str) -> str:
        """The opening sentence of a text; English readers get the opening of its translation."""
        en = _EN_SENTENCE_END_RE.split(str((self.tr.get(ask) or {}).get(key) or "").strip(), maxsplit=1)[0]
        return bi_span(zh, en) if zh and en else zh_only(_esc(zh)) if self.bilingual else _esc(zh)

    def lead(self, ask: str, key: str, zh: str) -> str:
        """The part of a story that stays visible while its text is folded."""
        return f'<p class="story-lead">{self.first(ask, key, zh)}</p>' if zh else ""

    def fallback_note(self, ask: str) -> str:
        return _FALLBACK_NOTE if self.failed(ask) else ""

    def rail(self, ask: str, headline: str) -> str:
        en = (self.tr.get(ask) or {}).get("headline")
        short = rail_short(headline, False)
        if en:
            return bi_span(short, rail_short(str(en), True))
        return zh_only(_esc(short)) if self.bilingual else _esc(short)

    def figcaption(self, ask: str, caption: Any, credit: Any) -> str:
        """Caption + credit; any part without an English version is hidden in the English view."""
        credit_html = ""
        if _esc(credit):
            label = self.ui("图：", "Photo: ")
            credit_en = (self.tr.get(ask) or {}).get("photo_credit")
            if not self.bilingual or not contains_cjk(str(credit)):
                credit_html = f'<span class="photo-credit">{label}{_esc(credit)}</span>'
            elif credit_en:
                credit_html = f'<span class="photo-credit">{label}{bi_span(str(credit).strip(), credit_en)}</span>'
            else:
                credit_html = f'<span class="photo-credit lang-zh">{label}{_esc(credit)}</span>'
        caption_html, en = _esc(caption), self.captions.get(ask)
        if self.bilingual and caption_html:
            caption_html = bi_span(str(caption).strip(), en) if en else zh_only(caption_html)
        return f"<figcaption>{caption_html}{credit_html}</figcaption>"

    def alt(self, ask: str, zh: Any) -> str:
        if self.bilingual:
            return self.attr("alt", str(zh or ""), self.captions.get(ask) or "News photo")
        return f' alt="{_esc(zh)}"'

    def html_attrs(self, title_zh: str, title_en: str) -> str:
        if not self.bilingual:
            return ""
        return f' data-lang="zh" data-title-zh="{_esc(title_zh)}" data-title-en="{_esc(title_en)}"'

    def lang_button(self) -> str:
        if not self.bilingual:
            return ""
        return ('\n      <span class="tool-sep">/</span>'
                '\n      <button type="button" class="tool-btn" id="btn-lang" title="Switch to English">'
                f'{LANG_ICON_SVG}<span class="lang-label">EN</span></button>')

    def colophon(self, run_key: str, funnel_stats: dict[str, Any] | None, selected: int) -> str:
        stats = funnel_stats if isinstance(funnel_stats, dict) else {}
        sources = _as_int(stats.get("sources") or stats.get("source_count"))
        raw = _as_int(stats.get("raw_count") or stats.get("raw_items") or stats.get("fetched"))
        hours = _as_int(stats.get("window_hours") or stats.get("hours"))
        chosen = _as_int(stats.get("selected_count") or stats.get("selected")) or selected
        if sources and raw and hours:
            lead = self.ui(f"本期自 {sources} 个信源、过去 {hours} 小时 {raw} 条抓取中精选 {chosen} 篇。",
                           f"Selected {chosen} stories from {raw} items across {sources} sources over the past {hours}h.")
        elif sources and chosen:
            lead = self.ui(f"本期自 {sources} 个信源精选 {chosen} 篇。",
                           f"Selected {chosen} stories from {sources} sources.")
        else:
            lead = self.ui(f"本期精选 {chosen} 篇。", f"Selected {chosen} stories.")
        return (f"<span>{lead}</span><span>"
                f"{self.ui(f'Intel Hub 离线单文件版 · {run_key.strip()}', f'Intel Hub Offline Edition · {run_key.strip()}')}</span>")
