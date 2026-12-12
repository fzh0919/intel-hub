"""Atomic daily and weekly Markdown archive writer (L1)."""

from __future__ import annotations

import os
import re
from pathlib import Path

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")


class MarkdownArchive:
    """Writes durable daily and weekly Markdown backups via temp-file + os.replace."""

    def __init__(self, archive_dir: Path) -> None:
        self.archive_dir = Path(archive_dir)

    def write_html(self, run_key: str, content: str) -> Path:
        """Atomically persist a rendered briefing HTML under html/{run_key}.html."""
        return self._atomic_write("html", run_key, content, suffix="html")

    def write_daily(self, uk_date: str, content: str) -> Path:
        """Atomically persist daily digest Markdown under daily/YYYY-MM-DD.md."""
        return self._atomic_write("daily", uk_date, content)

    def write_weekly(self, week_key: str, content: str) -> Path:
        """Atomically persist weekly review Markdown under weekly/YYYY-Www.md."""
        return self._atomic_write("weekly", week_key, content)

    def _atomic_write(self, subdir: str, key: str, content: str, *, suffix: str = "md") -> Path:
        if not _SAFE_KEY_RE.match(key):
            raise ValueError(f"Invalid archive key: {key!r}")
        target_dir = self.archive_dir / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{key}.{suffix}"
        tmp = target_dir / f".{key}.{suffix}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
        return target
