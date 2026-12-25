"""Pages through everything the hub has stored, newest first, by key instead of by position (L1).

A page starts after the last key of the previous one, so rows that arrive in between neither repeat nor hide others.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from src.storage.db.core import IntelDatabase
from src.storage.db.story_repo import hydrate_story

_USAGE_SQL = """
SELECT uk_date, stage, model_name, SUM(calls) AS calls, SUM(failures) AS failures,
       SUM(prompt_tokens) AS prompt_tokens, SUM(cached_tokens) AS cached_tokens, SUM(output_tokens) AS output_tokens
FROM (
    SELECT uk_date, stage, model_name, calls, failures, prompt_tokens, cached_tokens, output_tokens FROM llm_usage_daily
    UNION ALL
    SELECT uk_date, stage, model_name, 1, success = 0, prompt_tokens, cached_tokens, output_tokens FROM llm_usage_logs
)
WHERE uk_date >= ? GROUP BY uk_date, stage, model_name ORDER BY uk_date DESC, stage, model_name
"""


class CatalogRepo:
    """Read-only listings of briefings, stories, events, weekly reviews and model usage."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def _page(
        self, sql: str, filters: Sequence[tuple[str, Any]], *, order: str, limit: int
    ) -> list[sqlite3.Row]:
        used = [(clause, value) for clause, value in filters if value is not None]
        where = " AND ".join(clause for clause, _ in used) or "1"
        async with self.db.read_conn() as conn:
            return conn.execute(
                f"{sql} WHERE {where} ORDER BY {order} DESC LIMIT ?", [*(value for _, value in used), limit]).fetchall()

    async def digests(
        self, *, before: str | None = None, edition: str | None = None, since_date: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """List briefings."""
        rows = await self._page(
            "SELECT * FROM digest_runs",
            [("uk_date < ?", before), ("uk_date LIKE '%-' || ?", edition), ("uk_date >= ?", since_date)],
            order="uk_date", limit=limit)
        return [dict(row) for row in rows]

    async def stories(
        self, *, before: int | None = None, topic: str | None = None, storyline: str | None = None,
        since_date: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List briefing stories."""
        rows = await self._page(
            "SELECT * FROM digest_stories",
            [("id < ?", before), ("topic = ?", topic), ("storyline_key = ?", storyline), ("run_key >= ?", since_date)],
            order="id", limit=limit)
        return [hydrate_story(row) for row in rows]

    async def events(
        self, *, before: int | None = None, topic: str | None = None, since_ms: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """List events with the number of reports on each."""
        rows = await self._page(
            "SELECT id, title, topic, first_seen_ms, last_seen_ms, "
            "(SELECT COUNT(*) FROM event_entries l WHERE l.event_id = events.id) AS reports FROM events",
            [("id < ?", before), ("topic = ?", topic), ("last_seen_ms >= ?", since_ms)], order="id", limit=limit)
        return [dict(row) for row in rows]

    async def event_entries(self, event_id: int) -> list[dict[str, Any]]:
        """Return the reports on an event, oldest first."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT e.id AS intel_id, e.title_zh, e.summary_zh, e.published_at_ms, e.reprint_of, r.source_id, r.source_type, "
                "r.url FROM event_entries l JOIN intel_entries e ON e.id = l.intel_entry_id "
                "JOIN raw_items r ON r.id = e.raw_item_id WHERE l.event_id = ? ORDER BY e.published_at_ms, e.id",
                (event_id,)).fetchall()
        return [dict(row) for row in rows]

    async def weekly_reviews(self, *, before: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """List weekly reviews."""
        rows = await self._page("SELECT * FROM weekly_reviews", [("week_key < ?", before)], order="week_key", limit=limit)
        return [dict(row) for row in rows]

    async def usage(self, since_date: str) -> list[dict[str, Any]]:
        """Sum model calls and tokens per day, stage and model."""
        async with self.db.read_conn() as conn:
            return [dict(row) for row in conn.execute(_USAGE_SQL, (since_date,)).fetchall()]
