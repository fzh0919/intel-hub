"""Political leaning of news outlets, as labelled per source in the configuration (L0).

The label is background for the reader. It never decides what gets into a briefing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

Lean = Literal["left", "center", "right"]

_leans: dict[str, Lean] = {}


def configure_leans(leans: Mapping[str, Lean]) -> None:
    """Replace the labels for this process."""
    global _leans
    _leans = dict(leans)


def lean_of(source_id: Any) -> Lean | None:
    """Return the label of a source, if it has one."""
    return _leans.get(str(source_id or ""))
