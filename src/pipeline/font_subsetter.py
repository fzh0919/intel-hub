"""Per-issue WOFF2 font subsetting for fully offline HTML briefings (L4).

``fontTools`` is an optional runtime dependency. When it is missing, when the
font files are absent, or when subsetting fails for any reason, the module logs
a warning and returns a system-font CSS fallback so digest delivery never
blocks on typography.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from pathlib import Path
from typing import Any

try:  # container image installs fonttools; bare dev venvs may not
    from fontTools import subset
    from fontTools.ttLib import TTFont
except ImportError:  # pragma: no cover - exercised only on fontless machines
    subset = None  # type: ignore[assignment]
    TTFont = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DISPLAY_FONT = "NotoSerifSC-Bold.ttf"
BODY_FONT = "NotoSerifSC-Regular.ttf"

# Base ASCII plus the CJK punctuation, currency and direction glyphs that show
# up in mastheads, key figures and chart labels even when a story omits them.
_BASE_CHARS = (
    "".join(chr(code) for code in range(0x20, 0x7F))
    + "、。，：；！？「」『』（）《》〈〉【】—…·“”‘’％＋－／×÷°±£$€¥↑↓▲▼"
)

FALLBACK_FONT_CSS = (
    ":root{"
    '--font-display:"Noto Serif CJK SC","Songti SC","STSong","SimSun",serif;'
    '--font-body:"Noto Serif CJK SC","Songti SC","STSong","SimSun",serif;'
    '--font-ui:system-ui,-apple-system,"PingFang SC","Noto Sans CJK SC",'
    "Roboto,sans-serif;}"
)

_FALLBACK_META: dict[str, Any] = {"embedded": False, "reason": "fallback"}

# resolved-path + mtime -> raw TTF bytes; static fonts never change per issue.
_raw_cache: dict[tuple[str, int], bytes] = {}


def _read_cached(path: Path) -> bytes:
    """Read a TTF once per (resolved path, mtime) and reuse the bytes."""
    stat = path.stat()
    key = (str(path.resolve()), int(stat.st_mtime))
    cached = _raw_cache.get(key)
    if cached is None:
        cached = path.read_bytes()
        _raw_cache[key] = cached
    return cached


def _subset_woff2(raw: bytes, charset: str) -> bytes:
    """Subset one static TTF into a WOFF2 payload (runs in a worker thread)."""
    if TTFont is None or subset is None:  # defensive: caller checks first
        raise RuntimeError("fontTools is not installed")
    font = TTFont(io.BytesIO(raw), recalcBBoxes=False, recalcTimestamp=False)
    try:
        options = subset.Options()
        options.flavor = "woff2"
        options.layout_features = ["kern", "tnum", "lnum"]
        options.hinting = False
        options.desubroutinize = True
        options.notdef_outline = True
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(text=charset)
        subsetter.subset(font)
        buffer = io.BytesIO()
        font.save(buffer)
        return buffer.getvalue()
    finally:
        font.close()


def _build_payloads(
    display_path: Path, body_path: Path, display_charset: str, body_charset: str
) -> tuple[bytes, bytes]:
    """Subset both fonts in one worker thread hop."""
    display = _subset_woff2(_read_cached(display_path), display_charset)
    body = _subset_woff2(_read_cached(body_path), body_charset)
    return display, body


def _font_face(family: str, weight: int, payload: bytes) -> str:
    encoded = base64.b64encode(payload).decode("ascii")
    return (
        f'@font-face{{font-family:"{family}";font-weight:{weight};font-style:normal;'
        f'font-display:swap;src:url("data:font/woff2;base64,{encoded}") format("woff2");}}'
    )


def _resolve_font_paths(fonts_dir: Path | None) -> tuple[Path, Path] | None:
    """Locate both static TTFs, logging a warning and returning None if absent."""
    base = Path(fonts_dir) if fonts_dir is not None else None
    display_path = base / DISPLAY_FONT if base is not None else None
    body_path = base / BODY_FONT if base is not None else None
    missing = [
        name for path, name in ((display_path, DISPLAY_FONT), (body_path, BODY_FONT))
        if path is None or not path.is_file()
    ]
    if missing:
        logger.warning(
            "Font files missing (%s); HTML briefings use system fonts", ", ".join(missing)
        )
        return None
    assert display_path is not None and body_path is not None
    return display_path, body_path


def _font_css(display: bytes, body: bytes) -> str:
    return (
        _font_face("IHDisplay", 700, display)
        + "\n"
        + _font_face("IHBodySerif", 400, body)
        + "\n"
        + ':root{--font-display:"IHDisplay","Noto Serif CJK SC","Songti SC",serif;'
        '--font-body:"IHBodySerif","Noto Serif CJK SC","Songti SC",serif;'
        '--font-ui:system-ui,-apple-system,"PingFang SC","Noto Sans CJK SC",Roboto,sans-serif;}'
    )


async def build_embedded_font_css(
    display_text: str,
    body_text: str,
    *,
    fonts_dir: Path | None,
    enabled: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Return ``(css, meta)`` with inline WOFF2 ``@font-face`` rules.

    Never raises: any missing dependency, missing file or subsetting error
    degrades to :data:`FALLBACK_FONT_CSS` with a warning.
    """
    if not enabled:
        logger.debug("Embedded fonts disabled; using system-font fallback")
        return FALLBACK_FONT_CSS, {**_FALLBACK_META, "reason": "disabled"}

    if subset is None or TTFont is None:
        logger.warning("fontTools is not installed; HTML briefings use system fonts")
        return FALLBACK_FONT_CSS, {**_FALLBACK_META, "reason": "fonttools_missing"}

    base = _resolve_font_paths(fonts_dir)
    if base is None:
        return FALLBACK_FONT_CSS, {**_FALLBACK_META, "reason": "fonts_missing"}
    display_path, body_path = base

    display_charset = "".join(sorted(set(display_text + _BASE_CHARS)))
    body_charset = "".join(sorted(set(body_text + _BASE_CHARS)))
    try:
        display, body = await asyncio.to_thread(
            _build_payloads, display_path, body_path, display_charset, body_charset
        )
    except Exception as exc:  # subsetting must never abort digest delivery
        logger.warning(
            "Font subsetting failed (%s: %s); using system-font fallback",
            type(exc).__name__,
            exc,
        )
        return FALLBACK_FONT_CSS, {**_FALLBACK_META, "reason": "subset_failed"}

    meta = {
        "embedded": True,
        "reason": "ok",
        "display_bytes": len(display),
        "body_bytes": len(body),
        "display_charset_size": len(display_charset),
        "body_charset_size": len(body_charset),
    }
    return _font_css(display, body), meta
