"""Small persistent state that must survive a restart: key/value pairs and HTTP validators (L1)."""

from __future__ import annotations

from src.common.time_utils import now_utc_ms
from src.storage.db.core import IntelDatabase


class StateRepo:
    """Key/value state plus the conditional-GET validators of each source."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def get(self, key: str) -> str | None:
        """Return the stored value, or None when the key was never set."""
        async with self.db.read_conn() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    async def set(self, key: str, value: str) -> None:
        """Insert or replace one value."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO app_state(key, value, updated_at_ms) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
                (key, value, now_utc_ms()),
            )

    async def get_prefix(self, prefix: str) -> dict[str, tuple[str, int]]:
        """Return value and update time of every key that starts with the prefix."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT key, value, updated_at_ms FROM app_state WHERE substr(key, 1, ?) = ?",
                (len(prefix), prefix)).fetchall()
        return {str(row["key"]): (str(row["value"]), int(row["updated_at_ms"])) for row in rows}

    async def delete_prefix(self, prefix: str) -> None:
        """Forget every key that starts with the prefix."""
        async with self.db.write_tx() as conn:
            conn.execute("DELETE FROM app_state WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))

    async def load_validators(self, source_id: str, url: str) -> tuple[str | None, str | None]:
        """Return (etag, last_modified) for a source, ignoring values saved for another URL."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT etag, last_modified FROM http_validators WHERE source_id = ? AND url = ?",
                (source_id, url),
            ).fetchone()
        return (row["etag"], row["last_modified"]) if row else (None, None)

    async def save_validators(
        self, source_id: str, url: str, etag: str | None, last_modified: str | None
    ) -> None:
        """Remember the validators of a feed whose items have all been stored."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO http_validators(source_id, url, etag, last_modified, updated_at_ms) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET url = excluded.url, "
                "etag = excluded.etag, last_modified = excluded.last_modified, updated_at_ms = excluded.updated_at_ms",
                (source_id, url, etag, last_modified, now_utc_ms()),
            )
