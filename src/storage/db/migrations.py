"""Ordered data migrations tracked by PRAGMA user_version (L1)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable

from src.common.entity_ids import canonical_entity_id

logger = logging.getLogger(__name__)

_LEGACY_STRIP_RE = re.compile(r"[^A-Z0-9._-]+")


def _repaired_entity_id(entity_type: str, old_id: str, display_name: str) -> str:
    """Rebuild ids that lost their non-ASCII part, e.g. '腾讯AI' stored as 'AI'."""
    lossy = _LEGACY_STRIP_RE.sub("_", display_name.strip().upper()).strip("_")
    if entity_type != "TICKER" and not display_name.isascii() and old_id == lossy:
        return canonical_entity_id(display_name)
    return canonical_entity_id(old_id)


def _repair_entity_ids(conn: sqlite3.Connection) -> None:
    pairs = conn.execute("SELECT DISTINCT entity_type, canonical_id, display_name FROM item_entities").fetchall()
    changes = [
        (new_id, entity_type, old_id, name)
        for entity_type, old_id, name in pairs
        if (new_id := _repaired_entity_id(entity_type, old_id, name)) and new_id != old_id
    ]
    if not changes:
        return
    conn.execute("CREATE TEMP TABLE touched_entries (id INTEGER PRIMARY KEY)")
    for change in changes:
        conn.execute(
            "INSERT OR IGNORE INTO touched_entries SELECT intel_entry_id FROM item_entities "
            "WHERE entity_type = ? AND canonical_id = ? AND display_name = ?",
            change[1:],
        )
    where = "WHERE entity_type = ? AND canonical_id = ? AND display_name = ?"
    for change in changes:
        # The entry may already list the entity under its proper id: keep that row.
        conn.execute(f"UPDATE OR IGNORE item_entities SET canonical_id = ? {where}", change)
        conn.execute(f"DELETE FROM item_entities {where}", change[1:])
    conn.execute(
        """
        UPDATE intel_entries SET entities_text = COALESCE((
            SELECT group_concat(CASE WHEN canonical_id = display_name THEN canonical_id
                                     ELSE canonical_id || ' ' || display_name END, ' ')
            FROM item_entities WHERE intel_entry_id = intel_entries.id), '')
        WHERE id IN (SELECT id FROM touched_entries)
        """
    )
    conn.execute("DROP TABLE touched_entries")
    logger.info("Repaired %d entity id(s)", len(changes))


# Append only: position + 1 is the user_version a step leads to.
MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (_repair_entity_ids,)
LATEST_VERSION = len(MIGRATIONS)


def current_version(conn: sqlite3.Connection) -> int:
    """Return the schema version stored in the database file."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def run_migrations(conn: sqlite3.Connection) -> None:
    """Apply outstanding steps inside the caller's transaction."""
    version = current_version(conn)
    if version > LATEST_VERSION:
        logger.warning("Database version %d is newer than this release (%d)", version, LATEST_VERSION)
        return
    for step in MIGRATIONS[version:]:
        step(conn)
    conn.execute(f"PRAGMA user_version = {LATEST_VERSION}")
