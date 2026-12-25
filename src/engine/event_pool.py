"""Offer briefings one candidate per event instead of one per article (L3)."""

from __future__ import annotations

from typing import Any

from src.storage.db.event_repo import EventRepo
from src.storage.db.intel_repo import IntelRepo

_MAX_RELATED = 6


def _rank(row: dict[str, Any]) -> tuple[int, bool, int]:
    """Best score first, originals before reprints, then the newest."""
    return -int(row["importance_score"]), row.get("reprint_of") is not None, -int(row["published_at_ms"])


class EventAwareIntelRepo:
    """An IntelRepo whose candidate pools contain every event once.

    The row that stands for an event lists the others in ``related_ids``.
    """

    def __init__(self, inner: IntelRepo, events: EventRepo) -> None:
        self._inner = inner
        self._events = events

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def fetch_unassigned_for_digest(self, *args: Any, **kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        """Evening candidates, one per event."""
        return await self._collapse(await self._inner.fetch_unassigned_for_digest(*args, **kwargs))

    async def fetch_recent_by_topic(self, *args: Any, **kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        """Morning candidates, one per event."""
        return await self._collapse(await self._inner.fetch_recent_by_topic(*args, **kwargs))

    async def _collapse(self, by_topic: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
        rows = sorted((row for topic_rows in by_topic.values() for row in topic_rows), key=_rank)
        siblings = await self._events.siblings([int(row["id"]) for row in rows])
        taken: set[int] = set()
        kept: dict[int, dict[str, Any]] = {}
        for row in rows:
            entry_id = int(row["id"])
            if entry_id in taken:
                continue
            related = [int(other["id"]) for other in siblings.get(entry_id, []) if int(other["id"]) != entry_id]
            taken.update(related)
            kept[entry_id] = {**row, "related_ids": related[:_MAX_RELATED]}
        return {
            topic: [kept[int(row["id"])] for row in topic_rows if int(row["id"]) in kept]
            for topic, topic_rows in by_topic.items()
        }


def with_related(entry_ids: list[int], entries_by_id: dict[int, dict[str, Any]]) -> list[int]:
    """Add the other reports of the same events to the entries of a planned story."""
    related = [
        other for entry_id in entry_ids for other in (entries_by_id.get(entry_id) or {}).get("related_ids") or []]
    return list(dict.fromkeys([*entry_ids, *related]))[:10]
