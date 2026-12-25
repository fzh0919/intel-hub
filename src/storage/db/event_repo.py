"""Events that several archive entries report on, and fingerprints of their texts (L1)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from src.common.time_utils import now_utc_ms
from src.storage.db.core import IntelDatabase

_MAX_ENTITY_IDS = 20


class EventRepo:
    """Links entries to events; an entry belongs to at most one event."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    # --- Reprints ---------------------------------------------------------------------

    async def recent_fingerprints(self, since_ms: int) -> list[tuple[int, int]]:
        """Return (raw item id, fingerprint) of extracted items, newest first."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT raw_item_id, simhash FROM text_fingerprints WHERE created_at_ms >= ? "
                "ORDER BY created_at_ms DESC", (since_ms,)).fetchall()
        return [(int(row["raw_item_id"]), int(row["simhash"])) for row in rows]

    async def save_fingerprint(self, raw_item_id: int, simhash: int, *, now_ms: int | None = None) -> None:
        """Remember the fingerprint of an extracted item."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO text_fingerprints(raw_item_id, simhash, created_at_ms) VALUES (?, ?, ?)",
                (raw_item_id, simhash, now_ms if now_ms is not None else now_utc_ms()))

    async def raw_text(self, raw_item_id: int) -> str:
        """Return the stored text of a raw item, empty once it was cleared."""
        async with self.db.read_conn() as conn:
            row = conn.execute("SELECT raw_text FROM raw_items WHERE id = ?", (raw_item_id,)).fetchone()
        return str(row["raw_text"] or "") if row else ""

    async def copy_extraction(
        self, *, from_raw_id: int, to_raw_id: int, prompt_version: str, published_at_ms: int, now_ms: int
    ) -> int | None:
        """Give a reprint the extraction of the original; returns the new entry id."""
        async with self.db.write_tx() as conn:
            source = conn.execute(
                "SELECT * FROM intel_entries WHERE raw_item_id = ? AND prompt_version = ? LIMIT 1",
                (from_raw_id, prompt_version)).fetchone()
            if source is None:
                return None
            existing = conn.execute(
                "SELECT id FROM intel_entries WHERE raw_item_id = ? AND prompt_version = ? LIMIT 1",
                (to_raw_id, prompt_version)).fetchone()
            if existing is not None:
                return int(existing["id"])
            entry_id = self._insert_copy(
                conn, source, to_raw_id=to_raw_id, published_at_ms=published_at_ms, now_ms=now_ms)
            conn.execute(
                "INSERT OR IGNORE INTO event_entries(intel_entry_id, event_id) "
                "SELECT ?, event_id FROM event_entries WHERE intel_entry_id = ?", (entry_id, source["id"]))
            conn.execute("UPDATE raw_items SET status = 'EXTRACTED', error_msg = NULL WHERE id = ?", (to_raw_id,))
        return entry_id

    @staticmethod
    def _insert_copy(
        conn: sqlite3.Connection, source: sqlite3.Row, *, to_raw_id: int, published_at_ms: int, now_ms: int
    ) -> int:
        copied = (
            "topic, importance_score, stance, title_zh, summary_zh, key_claims_json, catalysts_json, "
            "quotes_json, entities_text, model_name, prompt_version")
        cursor = conn.execute(
            f"INSERT INTO intel_entries (raw_item_id, published_at_ms, extracted_at_ms, reprint_of, {copied}) "
            f"SELECT ?, ?, ?, COALESCE(reprint_of, id), {copied} FROM intel_entries WHERE id = ?",
            (to_raw_id, published_at_ms, now_ms, source["id"]))
        assert cursor.lastrowid is not None
        conn.execute(
            "INSERT INTO item_entities (intel_entry_id, entity_type, canonical_id, display_name, sentiment, "
            "confidence, importance_score, stance, published_at_ms) "
            "SELECT ?, entity_type, canonical_id, display_name, sentiment, confidence, importance_score, stance, ? "
            "FROM item_entities WHERE intel_entry_id = ?",
            (cursor.lastrowid, published_at_ms, source["id"]))
        return int(cursor.lastrowid)

    # --- Events -----------------------------------------------------------------------

    async def entries_sharing_entities(
        self, entity_ids: Sequence[str], *, since_ms: int, until_ms: int
    ) -> list[dict[str, Any]]:
        """Return linked entries of a period that name any of the entities, newest first."""
        wanted = list(dict.fromkeys(entity_ids))[:_MAX_ENTITY_IDS]
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT e.id, e.title_zh, l.event_id, e.published_at_ms FROM intel_entries e "
                "JOIN event_entries l ON l.intel_entry_id = e.id WHERE e.id IN ("
                f"SELECT intel_entry_id FROM item_entities WHERE canonical_id IN ({marks}) "
                "AND published_at_ms BETWEEN ? AND ?) ORDER BY e.published_at_ms DESC LIMIT 300",
                [*wanted, since_ms, until_ms]).fetchall()
            found = [{**dict(row), "entities": []} for row in rows]
            by_id = {entry["id"]: entry for entry in found}
            if by_id:
                ids = ",".join(str(int(entry_id)) for entry_id in by_id)
                for row in conn.execute(
                    f"SELECT intel_entry_id, canonical_id, display_name FROM item_entities WHERE intel_entry_id IN ({ids})"
                ):
                    by_id[row["intel_entry_id"]]["entities"].append(
                        {"canonical_id": row["canonical_id"], "display_name": row["display_name"]})
            return found

        return await self.db.run_read(_query)

    async def link(
        self, entry_id: int, event_id: int | None, *, title: str, topic: str, published_at_ms: int
    ) -> int:
        """Add an entry to an event, or start a new event with it; returns the event id."""
        async with self.db.write_tx() as conn:
            if event_id is None:
                cursor = conn.execute(
                    "INSERT INTO events(title, topic, first_seen_ms, last_seen_ms) VALUES (?, ?, ?, ?)",
                    (title[:200], topic, published_at_ms, published_at_ms))
                assert cursor.lastrowid is not None
                event_id = int(cursor.lastrowid)
            else:
                conn.execute(
                    "UPDATE events SET first_seen_ms = MIN(first_seen_ms, ?), last_seen_ms = MAX(last_seen_ms, ?) "
                    "WHERE id = ?", (published_at_ms, published_at_ms, event_id))
            conn.execute(
                "INSERT OR REPLACE INTO event_entries(intel_entry_id, event_id) VALUES (?, ?)", (entry_id, event_id))
        return event_id

    async def split(self, entry_id: int) -> int | None:
        """Move an entry that was merged by mistake into an event of its own."""
        async with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT e.title_zh, e.topic, e.published_at_ms, "
                "(SELECT COUNT(*) FROM event_entries o WHERE o.event_id = l.event_id) AS members "
                "FROM event_entries l JOIN intel_entries e ON e.id = l.intel_entry_id WHERE l.intel_entry_id = ?",
                (entry_id,)).fetchone()
            if row is None or int(row["members"]) < 2:
                return None
            cursor = conn.execute(
                "INSERT INTO events(title, topic, first_seen_ms, last_seen_ms) VALUES (?, ?, ?, ?)",
                (row["title_zh"][:200], row["topic"], row["published_at_ms"], row["published_at_ms"]))
            assert cursor.lastrowid is not None
            conn.execute(
                "UPDATE event_entries SET event_id = ? WHERE intel_entry_id = ?", (cursor.lastrowid, entry_id))
        return int(cursor.lastrowid)

    async def siblings(self, entry_ids: Sequence[int]) -> dict[int, list[dict[str, Any]]]:
        """Return, per entry, every entry of the same event including itself, oldest first."""
        wanted = [int(entry_id) for entry_id in entry_ids]
        if not wanted:
            return {}
        marks = ",".join("?" for _ in wanted)

        def _query(conn: sqlite3.Connection) -> dict[int, list[dict[str, Any]]]:
            events = {
                int(row["intel_entry_id"]): int(row["event_id"]) for row in conn.execute(
                    f"SELECT intel_entry_id, event_id FROM event_entries WHERE intel_entry_id IN ({marks})", wanted)}
            members: dict[int, list[dict[str, Any]]] = {event_id: [] for event_id in events.values()}
            if members:
                ids = ",".join(str(event_id) for event_id in members)
                for row in conn.execute(
                    "SELECT l.event_id, e.id, e.title_zh, e.published_at_ms, e.reprint_of, r.source_id, r.source_type, "
                    "r.url FROM event_entries l JOIN intel_entries e ON e.id = l.intel_entry_id "
                    f"JOIN raw_items r ON r.id = e.raw_item_id WHERE l.event_id IN ({ids}) ORDER BY e.published_at_ms, e.id"
                ):
                    members[row["event_id"]].append(dict(row))
            return {entry_id: members[event_id] for entry_id, event_id in events.items()}

        return await self.db.run_read(_query)

    async def merge_stats(self, since_ms: int) -> dict[str, int]:
        """Count recent entries, the events they form and the reprints among them."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS entries, COUNT(DISTINCT l.event_id) AS events, "
                "COALESCE(SUM(e.reprint_of IS NOT NULL), 0) AS reprints "
                "FROM event_entries l JOIN intel_entries e ON e.id = l.intel_entry_id WHERE e.extracted_at_ms >= ?",
                (since_ms,)).fetchone()
        return {key: int(row[key]) for key in ("entries", "events", "reprints")}
