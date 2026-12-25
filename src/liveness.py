"""Per-component liveness beats behind the container healthcheck (L5).

One shared timestamp hides a stuck loop as long as any other loop still runs, so
every long-running component reports on its own and has its own allowed silence.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from src.healthcheck import write_heartbeat


class Liveness:
    """Collects component beats and persists them to the heartbeat file."""

    def __init__(self, path: Path, *, now_fn: Callable[[], float] = time.time) -> None:
        self._path = path
        self._now_fn = now_fn
        self._components: dict[str, dict[str, float]] = {}

    def register(self, name: str, *, max_silence_sec: float) -> None:
        """Start expecting beats from a component; registration counts as the first beat."""
        self._components[name] = {"ts": self._now_fn(), "max_silence_sec": float(max_silence_sec)}
        self._write()

    def beat(self, name: str) -> None:
        """Record progress for a registered component; unregistered names are ignored."""
        component = self._components.get(name)
        if component is not None:
            component["ts"] = self._now_fn()
            self._write()

    def _write(self) -> None:
        write_heartbeat(self._path, self._now_fn(), components=self._components)
