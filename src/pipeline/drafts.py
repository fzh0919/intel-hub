"""Finished parts of an unfinished briefing, so that a retry continues instead of starting over (L4)."""

from __future__ import annotations

import json
import logging
from typing import Any

from src.storage.db.state_repo import StateRepo

logger = logging.getLogger(__name__)
_MAX_AGE_MS = 3 * 3_600_000


class IssueDraft:
    """Parts of one issue. Without a state repository nothing is stored, as in previews."""

    def __init__(self, state: StateRepo | None, run_key: str) -> None:
        self._state = state
        self._prefix = f"draft:{run_key}:"
        self._parts: dict[str, Any] = {}

    async def load(self, now_ms: int) -> None:
        """Read what an earlier attempt finished, or drop it.

        An old draft would miss newer items. Parts without a saved plan belong to stories that the
        retry may number differently, for example after a fallback plan, which is never saved.
        """
        if self._state is None:
            return
        rows = await self._state.get_prefix(self._prefix)
        if rows and (f"{self._prefix}plan" not in rows
                     or min(updated for _, updated in rows.values()) < now_ms - _MAX_AGE_MS):
            await self.clear()
            return
        self._parts = {key.removeprefix(self._prefix): json.loads(value) for key, (value, _) in rows.items()}
        if self._parts:
            logger.info("Continuing %s with %d finished part(s)", self._prefix, len(self._parts))

    def part(self, name: str) -> Any:
        """Return a finished part, or None."""
        return self._parts.get(name)

    async def save(self, name: str, value: Any) -> None:
        """Store a finished part. Failing to do so only costs time on a retry."""
        if self._state is None:
            return
        try:
            await self._state.set(f"{self._prefix}{name}", json.dumps(value, ensure_ascii=False))
        except Exception as exc:
            logger.warning("Could not save draft part %s: %s", name, type(exc).__name__)

    async def clear(self) -> None:
        """Forget the draft once the issue is stored."""
        self._parts = {}
        if self._state is not None:
            await self._state.delete_prefix(self._prefix)
