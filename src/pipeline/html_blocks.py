"""Hairline visual-block renderers for offline briefings (L4).

Shared HTML/URL helpers live here so :mod:`html_renderer` can reuse them
without duplicating escaping logic. Every interpolated value is escaped and
every link passes :func:`safe_http_url`.
"""

from __future__ import annotations

import html
import math
import re
from typing import Any
from urllib.parse import urlsplit

_DIGIT_RE = re.compile(r"[0-9]")
_GENERIC_SOURCE_RE = re.compile(r"^(来源|原文|核实|讨论|观点)\d*$")
_HOST_PREFIX_RE = re.compile(r"^(?:www|m|amp|feeds|rss|edition)\.")
_SOURCE_NAMES: dict[str, str] = {
    "bbc.co.uk": "BBC", "bbci.co.uk": "BBC", "bbc.com": "BBC",
    "reuters.com": "Reuters", "ft.com": "FT", "wsj.com": "WSJ",
    "bloomberg.com": "Bloomberg", "theguardian.com": "The Guardian",
    "economist.com": "The Economist", "nytimes.com": "NYT",
    "washingtonpost.com": "WaPo", "apnews.com": "AP", "cnbc.com": "CNBC",
    "npr.org": "NPR", "aljazeera.com": "Al Jazeera", "dw.com": "DW",
    "france24.com": "France 24", "sky.com": "Sky News", "cnn.com": "CNN",
    "politico.eu": "Politico EU", "politico.com": "Politico",
    "euractiv.com": "Euractiv", "thehill.com": "The Hill",
    "thediplomat.com": "The Diplomat", "scmp.com": "SCMP",
    "channelnewsasia.com": "CNA", "nikkei.com": "Nikkei", "caixin.com": "财新",
    "federalreserve.gov": "Fed", "bankofengland.co.uk": "BoE",
    "ecb.europa.eu": "ECB", "news.ycombinator.com": "Hacker News",
    "hn.algolia.com": "Hacker News", "reddit.com": "Reddit",
    "github.com": "GitHub", "raw.githubusercontent.com": "GitHub",
    "youtube.com": "YouTube", "youtu.be": "YouTube",
    "techcrunch.com": "TechCrunch", "theverge.com": "The Verge",
    "arstechnica.com": "Ars Technica", "wired.com": "Wired",
    "technologyreview.com": "MIT Tech Review", "spectrum.ieee.org": "IEEE Spectrum",
    "openai.com": "OpenAI", "deepmind.google": "DeepMind",
    "research.google": "Google Research", "anthropic.com": "Anthropic",
    "developer.nvidia.com": "NVIDIA", "nvidia.com": "NVIDIA",
    "huggingface.co": "Hugging Face", "blog.cloudflare.com": "Cloudflare",
    "cloudflare.com": "Cloudflare", "bair.berkeley.edu": "BAIR",
    "simonwillison.net": "Simon Willison", "interconnects.ai": "Interconnects",
    "latent.space": "Latent Space", "noahpinion.blog": "Noahpinion",
    "pekingnology.com": "Pekingnology", "marginalrevolution.com": "Marginal Revolution",
    "eugeneyan.com": "Eugene Yan", "lilianweng.github.io": "Lil'Log",
    "magazine.sebastianraschka.com": "Ahead of AI", "adamtooze.substack.com": "Chartbook",
    "importai.substack.com": "Import AI", "stratechery.com": "Stratechery",
    "semianalysis.com": "SemiAnalysis", "theinformation.com": "The Information",
    "axios.com": "Axios", "semafor.com": "Semafor", "arxiv.org": "arXiv",
}


def source_label_from_url(url: str, fallback_label: str = "") -> str:
    """Resolve a human-readable publisher name from a URL when label is generic."""
    cleaned = fallback_label.strip()
    if cleaned and not _GENERIC_SOURCE_RE.match(cleaned):
        return cleaned
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if not host:
        return cleaned or "来源"
    parts = host.split(".")
    for idx in range(len(parts) - 1):
        candidate = ".".join(parts[idx:])
        if candidate in _SOURCE_NAMES:
            return _SOURCE_NAMES[candidate]
    return _HOST_PREFIX_RE.sub("", host) or host


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else "").strip(), quote=True)


def safe_http_url(url: str | None) -> str | None:
    """Return a stripped URL only for absolute http(s) URLs with a netloc."""
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    return cleaned if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else None


def _link(label: str, url: str | None) -> str:
    valid = safe_http_url(url)
    if not valid:
        return _esc(label)
    return f'<a href="{_esc(valid)}" target="_blank" rel="noopener noreferrer">{_esc(label)}</a>'


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def bi_block(zh_html: str, en_html: str, bilingual: bool = True) -> str:
    """Pair two pre-rendered blocks for the ZH/EN toggle; without English the block is hidden in EN."""
    if not en_html:
        return f'<div class="lang-zh">{zh_html}</div>' if bilingual and zh_html else zh_html
    return f'<div class="lang-zh">{zh_html}</div><div class="lang-en">{en_html}</div>'


def _render_figures(blocks: dict[str, Any], en_blocks: dict[str, Any] | None = None,
                    bilingual: bool = False) -> str:
    zh = _figures_html(blocks)
    has_en = bool(zh and en_blocks and en_blocks.get("key_figures"))
    return bi_block(zh, _figures_html(en_blocks) if has_en else "", bilingual)


def _figures_html(blocks: dict[str, Any]) -> str:
    valid = []
    for item in _get(blocks, "key_figures") or []:
        num, label = str(_get(item, "num") or "").strip(), str(_get(item, "label") or "").strip()
        if num and label and _DIGIT_RE.search(num):
            valid.append(item)
        if len(valid) == 3:
            break
    if len(valid) < 2:
        return ""
    cells = []
    for item in valid:
        direction = str(_get(item, "direction") or "neutral")
        marker = "▲ " if direction == "up" else ("▼ " if direction == "down" else "")
        unit = _esc(_get(item, "unit"))
        small = f"<small>{unit}</small>" if unit else ""
        cls = f"fig {direction}" if direction in {"up", "down"} else "fig"
        cells.append(f'<div class="{cls}"><b>{marker}{_esc(_get(item, "num"))}{small}</b>'
                     f'<span>{_esc(_get(item, "label"))}</span></div>')
    note = _esc(_get(blocks, "figures_note"))
    note_html = f'<p class="fig-note">{note}</p>' if note else ""
    return f'<div class="figs-wrap"><div class="figs">{"".join(cells)}</div>{note_html}</div>'


def _render_proportion(block: Any, lang: str = "zh") -> str:
    segments: list[tuple[float, str, Any]] = []
    for segment in _get(block, "segments") or []:
        try:
            value = float(_get(segment, "value") or 0)
        except (TypeError, ValueError):
            continue
        style = str(_get(segment, "style") or "solid")
        if math.isfinite(value) and value > 0:
            segments.append((value, style if style in {"solid", "hatch", "muted"} else "solid", segment))
    if len(segments) < 2:
        return ""
    bars = "".join(f'<i class="seg-{style}" style="flex:{value:.4g}"></i>' for value, style, _ in segments)
    labels = "".join(f'<span style="flex:{value:.4g}"><b>{_esc(_get(seg, "value_text"))}</b>'
                     f'{_esc(_get(seg, "label"))}</span>' for value, _, seg in segments)
    try:
        marker_pct = float(_get(block, "threshold_pct")) if _get(block, "threshold_pct") is not None else None
    except (TypeError, ValueError):
        marker_pct = None
    mark = ""
    if marker_pct is not None and math.isfinite(marker_pct) and 0 <= marker_pct <= 100:
        badge = _esc(_get(block, "threshold_label"))
        mark = f'<span class="bar-mark" style="left:{marker_pct:.2f}%"><em>{badge}</em></span>'
    title, subtitle, source = (_esc(_get(block, key)) for key in ("title", "subtitle", "source"))
    sub_html = f'<p class="fig-sub">{subtitle}</p>' if subtitle else ""
    caption = f"<figcaption>{source}</figcaption>" if source else ""
    return (f'<figure class="ed-fig"><h4>{title}</h4>{sub_html}'
            f'<div class="prop-bar{" has-mark" if mark else ""}" role="img" aria-label="{title}">'
            f'{bars}{mark}</div><div class="prop-labs">{labels}</div>{caption}</figure>')


def _render_cascade(block: Any, lang: str = "zh") -> str:
    en = lang == "en"
    steps = []
    for index, step in enumerate(_get(block, "steps") or [], start=1):
        text = _esc(_get(step, "text"))
        if not text:
            continue
        inferred = bool(_get(step, "inferred"))
        prefix = ("Inferred · " if en else "推断 · ") if inferred else ""
        cls = ' class="inferred"' if inferred else ""
        steps.append(f'<li{cls}><span class="cas-no">{index:02d} · {prefix}'
                     f'{_esc(_get(step, "label"))}</span><p>{text}</p></li>')
    if len(steps) < 2:
        return ""
    return (f'<div class="ed-block"><h4 class="block-head">{_esc(_get(block, "title") or ("Cascade" if en else "传导路径"))}'
            f'</h4><ol class="cas-list">{"".join(steps)}</ol></div>')


def _render_timeline(block: Any, lang: str = "zh") -> str:
    en = lang == "en"
    items = []
    for node in _get(block, "items") or []:
        text = _esc(_get(node, "text"))
        if not text:
            continue
        upcoming = bool(_get(node, "upcoming"))
        date = _esc(_get(node, "date"))
        time_text = f"{'Upcoming' if en else '待观察'} · {date}" if upcoming else date
        cls = ' class="upcoming"' if upcoming else ""
        items.append(f'<li{cls}><time>{time_text}</time><p>{text}</p></li>')
    if len(items) < 3:
        return ""
    return (f'<div class="ed-block"><h4 class="block-head">{_esc(_get(block, "title") or ("Timeline" if en else "事件脉络"))}'
            f'</h4><ol class="tl-list">{"".join(items)}</ol></div>')


def _render_positions(block: Any, en_block: Any = None, bilingual: bool = False) -> str:
    zh = _positions_html(block, "zh")
    return bi_block(zh, _positions_html(en_block, "en") if zh and en_block else "", bilingual)


def _positions_html(block: Any, lang: str) -> str:
    en = lang == "en"
    valid = [row for row in (_get(block, "rows") or []) if _get(row, "actor") and _get(row, "summary")]
    if len(valid) < 2:
        return ""
    cells = []
    for row in valid:
        tag = _esc(_get(row, "tag"))
        tag_html = f"<em>{tag}</em>" if tag else ""
        cells.append(f'<li><div class="pos-who"><b>{_esc(_get(row, "actor"))}</b>{tag_html}</div>'
                     f'<div class="pos-what">{_esc(_get(row, "summary"))}</div></li>')
    core_gap = _esc(_get(block, "core_gap"))
    if core_gap:
        cells.append(f'<li class="pos-gap"><div class="pos-who"><b>{"Core Divide" if en else "核心分歧"}</b></div>'
                     f'<div class="pos-what">{core_gap}</div></li>')
    return (f'<div class="ed-block"><h4 class="block-head">{_esc(_get(block, "title") or ("Positions" if en else "各方立场"))}'
            f'</h4><ul class="pos-list">{"".join(cells)}</ul></div>')


def _render_primary(blocks: dict[str, Any], en_blocks: dict[str, Any] | None = None,
                    bilingual: bool = False) -> str:
    """At most one primary graphic: proportion bar > cascade > timeline."""
    for key, renderer in (("proportion_bar", _render_proportion), ("cascade", _render_cascade),
                          ("timeline", _render_timeline)):
        block = _get(blocks, key)
        if block is not None and (rendered := renderer(block)):
            en_block = (en_blocks or {}).get(key)
            return bi_block(rendered, renderer(en_block, "en") if en_block else "", bilingual)
    return ""
