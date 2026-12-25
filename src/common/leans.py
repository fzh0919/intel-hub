"""Political leaning of news outlets and notes on who is behind them, as set per source (L0).

Both are background for the reader. They never decide what gets into a briefing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

Lean = Literal["left", "center", "right"]

_leans: dict[str, Lean] = {}
_notes: dict[str, str] = {}


def configure_leans(leans: Mapping[str, Lean]) -> None:
    """Replace the labels for this process."""
    global _leans
    _leans = dict(leans)


def lean_of(source_id: Any) -> Lean | None:
    """Return the label of a source, if it has one."""
    return _leans.get(str(source_id or ""))


def configure_notes(notes: Mapping[str, str]) -> None:
    """Replace the outlet notes for this process."""
    global _notes
    _notes = dict(notes)


def note_of(source_id: Any) -> str | None:
    """Return the outlet note of a source, if it has one."""
    return _notes.get(str(source_id or ""))
