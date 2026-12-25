"""How the offline HTML edition of a briefing is produced (L4)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class HtmlOptions:
    """Switches for the HTML edition; ``enabled=False`` sends the full text as messages instead."""

    enabled: bool = True
    embed_fonts: bool = True
    bilingual: bool = True
    images: bool = False
    max_photos: int = 6
    fonts_dir: Path | None = None
    bot_username: str = ""


DEFAULT_HTML_OPTIONS = HtmlOptions()
