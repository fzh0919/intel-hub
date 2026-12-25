"""Repository for raw_items queue state machine and source_health circuit breaker (L1)."""

from __future__ import annotations

import sqlite3

from src.common.schemas import SourceHealthRecord
from src.storage.db.core import IntelDatabase

_STATUS_KEYS = ("PENDING", "TRIAGED", "EXTRACTED", "REJECTED", "FAILED")

_INSERT_RAW_SQL = """
    INSERT INTO raw_items (
        source_type, source_id, external_id, url, canonical_url_hash,
        content_hash, topic_hint, title, author, published_at_ms,
        published_at_estimated, ingested_at_ms, raw_text, char_count, status
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
"""


def _lookup_duplicate(
    conn: sqlite3.Connection,
    canonical_url_hash: str | None,
    source_id: str,
    external_id: str | None,
    content_hash: str | None,
) -> tuple[int, str] | None:
    """Return (raw_item_id, matched_by) using the shared read/write connection."""
    if canonical_url_hash:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE canonical_url_hash = ? LIMIT 1",
            (canonical_url_hash,),
        ).fetchone()
        if row:
            return int(row["id"]), "canonical_url_hash"
    if external_id:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = ? AND external_id = ? LIMIT 1",
            (source_id, external_id),
        ).fetchone()
        if row:
            return int(row["id"]), "external_id"
    if content_hash:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE content_hash = ? LIMIT 1",
            (content_hash,),
        ).fetchone()
        if row:
            return int(row["id"]), "content_hash"
    return None


def _raw_insert_params(
    *,
    source_type: str,
    source_id: str,
    external_id: str | None,
    url: str | None,
    canonical_url_hash: str | None,
    content_hash: str | None,
    topic_hint: str,
    title: str,
    author: str | None,
    published_at_ms: int,
    published_at_estimated: bool,
    ingested_at_ms: int,
    raw_text: str,
    char_count: int | None,
) -> tuple[object, ...]:
    computed_chars = len(raw_text) if char_count is None else char_count
    return (
        source_type,
        source_id,
        external_id,
        url,
        canonical_url_hash,
        content_hash,
        topic_hint,
        title,
        author,
        published_at_ms,
        int(published_at_estimated),
        ingested_at_ms,
        raw_text,
        computed_chars,
    )



def _row_to_health(row: sqlite3.Row) -> SourceHealthRecord:
    return SourceHealthRecord(
        source_id=row["source_id"],
        source_type=row["source_type"],
        last_attempt_at_ms=row["last_attempt_at_ms"],
        last_success_at_ms=row["last_success_at_ms"],
        consecutive_failures=row["consecutive_failures"],
        cooldown_until_ms=row["cooldown_until_ms"],
        last_error=row["last_error"],
        items_ingested_total=row["items_ingested_total"],
    )


class RawRepo:
    """Async repository over raw_items and source_health tables."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def find_duplicate(
        self,
        canonical_url_hash: str | None,
        source_id: str,
        external_id: str | None,
        content_hash: str | None,
    ) -> tuple[int, str] | None:
        """Return (raw_item_id, matched_by) if item matches URL, external_id, or content."""
        async with self.db.read_conn() as conn:
            return _lookup_duplicate(conn, canonical_url_hash, source_id, external_id, content_hash)

    async def insert_raw(
        self,
        *,
        source_type: str,
        source_id: str,
        external_id: str | None = None,
        url: str | None = None,
        canonical_url_hash: str | None = None,
        content_hash: str | None = None,
        topic_hint: str = "general",
        title: str,
        author: str | None = None,
        published_at_ms: int,
        published_at_estimated: bool = False,
        ingested_at_ms: int,
        raw_text: str,
        char_count: int | None = None,
    ) -> int:
        """Insert a new pure-text raw item in PENDING state and return its row ID."""
        params = _raw_insert_params(
            source_type=source_type,
            source_id=source_id,
            external_id=external_id,
            url=url,
            canonical_url_hash=canonical_url_hash,
            content_hash=content_hash,
            topic_hint=topic_hint,
            title=title,
            author=author,
            published_at_ms=published_at_ms,
            published_at_estimated=published_at_estimated,
            ingested_at_ms=ingested_at_ms,
            raw_text=raw_text,
            char_count=char_count,
        )
        async with self.db.write_tx() as conn:
            cur = conn.execute(_INSERT_RAW_SQL, params)
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    async def insert_raw_if_new(
        self,
        *,
        source_type: str,
        source_id: str,
        external_id: str | None = None,
        url: str | None = None,
        canonical_url_hash: str | None = None,
        content_hash: str | None = None,
        topic_hint: str = "general",
        title: str,
        author: str | None = None,
        published_at_ms: int,
        published_at_estimated: bool = False,
        ingested_at_ms: int,
        raw_text: str,
        char_count: int | None = None,
    ) -> tuple[int, bool, str | None]:
        """Atomically dedup-check and insert; return (raw_id, is_duplicate, matched_by)."""
        params = _raw_insert_params(
            source_type=source_type,
            source_id=source_id,
            external_id=external_id,
            url=url,
            canonical_url_hash=canonical_url_hash,
            content_hash=content_hash,
            topic_hint=topic_hint,
            title=title,
            author=author,
            published_at_ms=published_at_ms,
            published_at_estimated=published_at_estimated,
            ingested_at_ms=ingested_at_ms,
            raw_text=raw_text,
            char_count=char_count,
        )
        async with self.db.write_tx() as conn:
            dup = _lookup_duplicate(conn, canonical_url_hash, source_id, external_id, content_hash)
            if dup is not None:
                return dup[0], True, dup[1]
            try:
                cur = conn.execute(_INSERT_RAW_SQL, params)
            except sqlite3.IntegrityError:
                dup = _lookup_duplicate(conn, canonical_url_hash, source_id, external_id, content_hash)
                if dup is not None:
                    return dup[0], True, dup[1]
                raise
            assert cur.lastrowid is not None
            return int(cur.lastrowid), False, None

    async def fetch_pending_for_triage(self, limit: int = 20) -> list[dict]:
        """Return PENDING items for triage: links sent by hand first, then the newest news."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, source_type, source_id, topic_hint, title, author, url,
                       published_at_ms, published_at_estimated, ingested_at_ms,
                       raw_text, char_count, retry_count
                FROM raw_items
                WHERE status = 'PENDING' AND raw_text IS NOT NULL
                ORDER BY source_id = 'telegram_adhoc' DESC, published_at_ms DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def expire_stale_pending(self, before_ms: int) -> int:
        """Drop news that waited too long to matter, so that a backlog cannot grow without end."""
        async with self.db.write_tx() as conn:
            return conn.execute(
                """
                UPDATE raw_items SET status = 'REJECTED', triage_reason = 'expired in backlog'
                WHERE status = 'PENDING' AND ingested_at_ms < ? AND source_id != 'telegram_adhoc'
                """,
                (before_ms,),
            ).rowcount

    async def fetch_triaged_for_extract(self, limit: int = 10) -> list[dict]:
        """Return highest-scoring TRIAGED raw items for Stage 2 extraction."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, source_type, source_id, topic_hint,
                       triage_score, triage_topic, triage_reason,
                       title, author, url, published_at_ms, published_at_estimated,
                       ingested_at_ms, raw_text, char_count, retry_count
                FROM raw_items
                WHERE status = 'TRIAGED' AND raw_text IS NOT NULL
                ORDER BY source_id = 'telegram_adhoc' DESC, COALESCE(triage_score, 0) DESC, published_at_ms DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def mark_triaged(
        self,
        raw_id: int,
        *,
        keep: bool,
        score: int,
        topic: str,
        reason: str,
        triaged_at_ms: int,
        prompt_version: str | None = None,
    ) -> None:
        """Persist Stage 1 triage result and transition PENDING -> TRIAGED or REJECTED."""
        next_status = "TRIAGED" if keep else "REJECTED"
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE raw_items
                SET status = ?, triage_score = ?, triage_topic = ?,
                    triage_reason = ?, triaged_at_ms = ?,
                    triage_prompt_version = ?, error_msg = NULL
                WHERE id = ?
                """,
                (
                    next_status,
                    score,
                    topic,
                    reason[:400],
                    triaged_at_ms,
                    prompt_version,
                    raw_id,
                ),
            )

    async def mark_extracted(self, raw_id: int) -> None:
        """Mark raw item as EXTRACTED after intel_entries commit."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE raw_items SET status = 'EXTRACTED', error_msg = NULL WHERE id = ?",
                (raw_id,),
            )

    async def record_prompt_failure(
        self,
        raw_id: int,
        error_msg: str,
        max_retries: int = 3,
    ) -> str:
        """Increment retry_count on prompt/schema failure; mark FAILED at max_retries."""
        clipped = error_msg[:500]
        async with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT status, retry_count FROM raw_items WHERE id = ?",
                (raw_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"raw_item {raw_id} not found")
            new_retries = int(row["retry_count"]) + 1
            next_status = "FAILED" if new_retries >= max_retries else str(row["status"])
            conn.execute(
                "UPDATE raw_items SET retry_count = ?, status = ?, error_msg = ? WHERE id = ?",
                (new_retries, next_status, clipped, raw_id),
            )
        return next_status

    async def requeue_failed(self) -> int:
        """Give failed items another round; those already scored continue at extraction."""
        async with self.db.write_tx() as conn:
            return conn.execute(
                "UPDATE raw_items SET status = CASE WHEN triaged_at_ms IS NULL THEN 'PENDING' ELSE 'TRIAGED' END, "
                "retry_count = 0 WHERE status = 'FAILED' AND raw_text IS NOT NULL").rowcount

    async def dismiss_failed(self) -> int:
        """Stop reporting failed items; the last error stays on the row."""
        async with self.db.write_tx() as conn:
            return conn.execute(
                "UPDATE raw_items SET status = 'REJECTED', triage_reason = 'dismissed after errors' "
                "WHERE status = 'FAILED'").rowcount

    async def count_by_status(self) -> dict[str, int]:
        """Return item counts grouped by raw_items.status."""
        counts = {status: 0 for status in _STATUS_KEYS}
        async with self.db.read_conn() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM raw_items GROUP BY status").fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["cnt"])
        return counts

    async def count_ingested_since(self, since_ms: int) -> int:
        """Return count of raw_items ingested at or after since_ms."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM raw_items WHERE ingested_at_ms >= ?",
                (int(since_ms),),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def get_health(self, source_id: str) -> SourceHealthRecord | None:
        """Fetch circuit-breaker state for a single source_id."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM source_health WHERE source_id = ?",
                (source_id,),
            ).fetchone()
        return _row_to_health(row) if row else None

    async def list_health(self) -> list[SourceHealthRecord]:
        """Return all source_health records ordered by source_id."""
        async with self.db.read_conn() as conn:
            rows = conn.execute("SELECT * FROM source_health ORDER BY source_id ASC").fetchall()
        return [_row_to_health(row) for row in rows]

    async def record_source_attempt(
        self,
        source_id: str,
        source_type: str,
        attempt_ms: int,
        success: bool,
        items_added: int = 0,
        error_msg: str | None = None,
        cooldown_until_ms: int | None = None,
    ) -> SourceHealthRecord:
        """Upsert source_health metrics and circuit-breaker counters."""
        clipped_err = error_msg[:500] if error_msg else None
        async with self.db.write_tx() as conn:
            if success:
                conn.execute(
                    """
                    INSERT INTO source_health (
                        source_id, source_type, last_attempt_at_ms, last_success_at_ms,
                        consecutive_failures, cooldown_until_ms, last_error, items_ingested_total
                    ) VALUES (?, ?, ?, ?, 0, NULL, NULL, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        source_type = excluded.source_type,
                        last_attempt_at_ms = excluded.last_attempt_at_ms,
                        last_success_at_ms = excluded.last_success_at_ms,
                        consecutive_failures = 0,
                        cooldown_until_ms = NULL,
                        last_error = NULL,
                        items_ingested_total = source_health.items_ingested_total + excluded.items_ingested_total
                    """,
                    (source_id, source_type, attempt_ms, attempt_ms, items_added),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO source_health (
                        source_id, source_type, last_attempt_at_ms, last_success_at_ms,
                        consecutive_failures, cooldown_until_ms, last_error, items_ingested_total
                    ) VALUES (?, ?, ?, NULL, 1, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        source_type = excluded.source_type,
                        last_attempt_at_ms = excluded.last_attempt_at_ms,
                        consecutive_failures = source_health.consecutive_failures + 1,
                        cooldown_until_ms = excluded.cooldown_until_ms,
                        last_error = excluded.last_error,
                        items_ingested_total = source_health.items_ingested_total + excluded.items_ingested_total
                    """,
                    (source_id, source_type, attempt_ms, cooldown_until_ms, clipped_err, items_added),
                )
            row = conn.execute("SELECT * FROM source_health WHERE source_id = ?", (source_id,)).fetchone()
            assert row is not None
            return _row_to_health(row)
