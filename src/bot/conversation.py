"""Short-term memory of the chat, so that a follow-up can leave out its subject (L5)."""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from src.common.time_utils import now_utc_ms

logger = logging.getLogger(__name__)

_KEY = "conversation"
_MAX_TURNS = 6
_EXPIRES_AFTER_MS = 30 * 60_000
_KEEP_FOR_RETRY_MS = 7 * 86_400_000
_ANSWER_CHARS = 1500


class StateStore(Protocol):
    """Small persistent key/value store."""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...


class Conversation:
    """The latest questions and answers; survives a restart when a store is given."""

    def __init__(self, state: StateStore | None = None) -> None:
        self._state = state
        self._turns: list[dict[str, Any]] | None = None

    async def _load(self) -> list[dict[str, Any]]:
        if self._turns is None:
            raw = await self._state.get(_KEY) if self._state is not None else None
            try:
                self._turns = list(json.loads(raw)) if raw else []
            except ValueError:
                logger.warning("Saved conversation is unreadable; starting a new one")
                self._turns = []
        return self._turns

    async def _save(self, turns: list[dict[str, Any]]) -> None:
        self._turns = turns
        if self._state is not None:
            await self._state.set(_KEY, json.dumps(turns, ensure_ascii=False))

    async def history(self, *, now_ms: int | None = None) -> list[tuple[str, str]]:
        """Return earlier turns, oldest first; a long pause or /new starts afresh."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        turns = [turn for turn in await self._load() if not turn.get("closed")]
        if not turns or ts_ms - int(turns[-1]["at"]) > _EXPIRES_AFTER_MS:
            return []
        return [(str(turn["q"]), str(turn["a"])) for turn in turns]

    async def add(self, question: str, answer: str, *, now_ms: int | None = None) -> int:
        """Remember a turn and return its id."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        turns = await self._load()
        turn_id = max([ts_ms, *(int(turn["at"]) + 1 for turn in turns)])
        kept = [turn for turn in turns if ts_ms - int(turn["at"]) <= _KEEP_FOR_RETRY_MS]
        await self._save([*kept, {"at": turn_id, "q": question, "a": answer[:_ANSWER_CHARS]}][-_MAX_TURNS:])
        return turn_id

    async def question(self, turn_id: int) -> str | None:
        """Return the question of a remembered turn."""
        return next((str(turn["q"]) for turn in await self._load() if int(turn["at"]) == turn_id), None)

    async def clear(self) -> None:
        """Stop using earlier turns as context; buttons below old answers keep working."""
        await self._save([{**turn, "closed": True} for turn in await self._load()])
