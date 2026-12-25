"""What the reader follows, mutes and rates (L1). Never leaves the local database."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from src.storage.db.core import IntelDatabase


def _vote(row: sqlite3.Row) -> dict[str, Any]:
    return {**dict(row), "entities": json.loads(row["entities_json"]), "sources": json.loads(row["sources_json"])}


class PreferenceRepo:
    """CRUD for follows, mutes and story ratings."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def save(
        self, *, kind: str, target_type: str, target: str, label: str, until_ms: int | None, now_ms: int
    ) -> None:
        """Follow or mute a target; one target is either followed or muted, never both."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO preferences(kind, target_type, target, label, until_ms, created_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(target_type, target) DO UPDATE SET kind = excluded.kind, "
                "label = excluded.label, until_ms = excluded.until_ms, created_at_ms = excluded.created_at_ms",
                (kind, target_type, target, label, until_ms, now_ms))

    async def list_active(self, now_ms: int) -> list[dict[str, Any]]:
        """Return follows and unexpired mutes, oldest first."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM preferences WHERE until_ms IS NULL OR until_ms > ? ORDER BY id", (now_ms,)).fetchall()
        return [dict(row) for row in rows]

    async def delete(self, preference_id: int) -> bool:
        """Remove one follow or mute."""
        async with self.db.write_tx() as conn:
            return conn.execute("DELETE FROM preferences WHERE id = ?", (preference_id,)).rowcount > 0

    async def rate(self, *, run_key: str, story: dict[str, Any], vote: int, now_ms: int) -> None:
        """Remember a rating together with what the story was about; a second rating replaces the first."""
        entries = story.get("linked_entries") or []
        entities = {str(entity["canonical_id"]) for entry in entries for entity in entry.get("entities") or []}
        sources = {str(entry["source_id"]) for entry in entries if entry.get("source_id")}
        async with self.db.write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO story_votes"
                "(run_key, story_code, vote, topic, entities_json, sources_json, created_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_key, story["story_code"], vote, story["topic"], json.dumps(sorted(entities), ensure_ascii=False),
                 json.dumps(sorted(sources), ensure_ascii=False), now_ms))

    async def list_votes(self, since_ms: int) -> list[dict[str, Any]]:
        """Return ratings given since a moment."""
        async with self.db.read_conn() as conn:
            rows = conn.execute("SELECT * FROM story_votes WHERE created_at_ms >= ?", (since_ms,)).fetchall()
        return [_vote(row) for row in rows]

    async def clear(self) -> None:
        """Forget every follow, mute and rating."""
        async with self.db.write_tx() as conn:
            conn.execute("DELETE FROM preferences")
            conn.execute("DELETE FROM story_votes")
