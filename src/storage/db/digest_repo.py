"""Repository for digest_runs, weekly_reviews, and llm_usage_logs (L1)."""

from __future__ import annotations

import json
from typing import Any

from src.common.time_utils import now_utc_ms
from src.storage.db.core import IntelDatabase

_IN_BATCH_SIZE = 500

_DIGEST_UPSERT_SQL = """
INSERT INTO digest_runs (
    uk_date, window_start_ms, window_end_ms, item_count,
    digest_markdown, archive_path, status, telegram_sent_at_ms,
    telegram_chunks_json, sent_chunks, html_archive_path,
    telegram_doc_sent, created_at_ms
) VALUES (?, ?, ?, ?, ?, ?, 'SYNTHESIZED', NULL, ?, 0, ?, 0, ?)
ON CONFLICT(uk_date) DO UPDATE SET
    window_start_ms = excluded.window_start_ms,
    window_end_ms = excluded.window_end_ms,
    item_count = excluded.item_count,
    digest_markdown = excluded.digest_markdown,
    archive_path = excluded.archive_path,
    telegram_chunks_json = excluded.telegram_chunks_json,
    html_archive_path = excluded.html_archive_path,
    telegram_doc_sent = CASE
        WHEN digest_runs.status = 'SENT' THEN digest_runs.telegram_doc_sent
        ELSE 0
    END,
    sent_chunks = CASE
        WHEN digest_runs.status = 'SENT' THEN digest_runs.sent_chunks
        ELSE 0
    END,
    status = CASE
        WHEN digest_runs.status = 'SENT' THEN 'SENT'
        ELSE 'SYNTHESIZED'
    END
"""


class DigestRepo:
    """Async repository for 2-phase digest commits, weekly reviews, and UTC quota logs."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        """Fetch digest_runs record for uk_date, or latest non-FAILED digest if omitted."""
        async with self.db.read_conn() as conn:
            if uk_date is not None:
                row = conn.execute("SELECT * FROM digest_runs WHERE uk_date = ?", (uk_date,)).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM digest_runs
                    WHERE status IN ('SYNTHESIZED', 'SENT')
                    ORDER BY created_at_ms DESC, uk_date DESC
                    LIMIT 1
                    """
                ).fetchone()
        return dict(row) if row else None

    async def commit_synthesized_digest(
        self,
        *,
        uk_date: str,
        window_start_ms: int,
        window_end_ms: int,
        entry_ids: list[int],
        digest_markdown: str,
        archive_path: str,
        telegram_chunks: list[str] | None = None,
        html_archive_path: str | None = None,
        created_at_ms: int | None = None,
        claim_entries: bool = True,
    ) -> int:
        """Phase 1 atomic commit: upsert digest_runs(SYNTHESIZED) and optionally stamp digest_id."""
        now_ms = created_at_ms if created_at_ms is not None else now_utc_ms()
        chunks_json = json.dumps(telegram_chunks, ensure_ascii=False) if telegram_chunks is not None else None
        claimed = 0
        async with self.db.write_tx() as conn:
            existing = conn.execute(
                "SELECT status, sent_chunks FROM digest_runs WHERE uk_date = ?",
                (uk_date,),
            ).fetchone()
            if existing is not None and (
                str(existing["status"]) == "SENT" or int(existing["sent_chunks"] or 0) > 0
            ):
                return 0
            conn.execute(
                _DIGEST_UPSERT_SQL,
                (
                    uk_date,
                    window_start_ms,
                    window_end_ms,
                    len(entry_ids),
                    digest_markdown,
                    archive_path,
                    chunks_json,
                    html_archive_path,
                    now_ms,
                ),
            )
            if claim_entries:
                for idx in range(0, len(entry_ids), _IN_BATCH_SIZE):
                    chunk = entry_ids[idx : idx + _IN_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"""
                        UPDATE intel_entries
                        SET digest_id = ?
                        WHERE digest_id IS NULL AND id IN ({placeholders})
                        """,
                        [uk_date, *chunk],
                    )
                    claimed += int(cur.rowcount)
        return claimed

    async def mark_digest_sent(
        self,
        uk_date: str,
        sent_at_ms: int,
        sent_chunks: int | None = None,
        doc_sent: bool | None = None,
    ) -> None:
        """Phase 2 commit: mark digest_runs row SENT after Telegram delivery succeeds."""
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE digest_runs
                SET status = 'SENT',
                    telegram_sent_at_ms = ?,
                    sent_chunks = COALESCE(?, sent_chunks),
                    telegram_doc_sent = CASE WHEN ? THEN 1 ELSE telegram_doc_sent END
                WHERE uk_date = ?
                """,
                (sent_at_ms, sent_chunks, int(bool(doc_sent)), uk_date),
            )

    async def mark_digest_doc_sent(self, uk_date: str) -> None:
        """Persist that the HTML document attachment was delivered for this digest."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE digest_runs SET telegram_doc_sent = 1 WHERE uk_date = ?",
                (uk_date,),
            )

    async def update_digest_progress(self, uk_date: str, sent_chunks: int) -> None:
        """Persist per-chunk delivery progress monotonically for resumable retries."""
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE digest_runs
                SET sent_chunks = MAX(sent_chunks, ?)
                WHERE uk_date = ? AND status != 'SENT'
                """,
                (max(0, int(sent_chunks)), uk_date),
            )

    async def get_latest_unsent_digest(self, edition_suffix: str | None = None) -> dict[str, Any] | None:
        """Return the newest SYNTHESIZED digest, optionally filtered by '-am' / '-pm' edition."""
        sql = "SELECT * FROM digest_runs WHERE status = 'SYNTHESIZED'"
        params: list[Any] = []
        if edition_suffix == "-pm":
            sql += " AND (uk_date LIKE '%' || ? OR LENGTH(uk_date) = 10)"
            params.append(edition_suffix)
        elif edition_suffix:
            sql += " AND uk_date LIKE '%' || ?"
            params.append(edition_suffix)
        sql += " ORDER BY created_at_ms DESC, uk_date DESC LIMIT 1"
        async with self.db.read_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    async def has_digest_before(self, before_ms: int) -> bool:
        """Return True when any briefing was produced before before_ms (i.e. not a fresh install)."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM digest_runs WHERE created_at_ms < ? LIMIT 1", (int(before_ms),)
            ).fetchone()
        return row is not None

    async def mark_digest_failed(self, uk_date: str) -> None:
        """Mark digest_runs row FAILED when delivery or synthesis fails permanently."""
        async with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE digest_runs SET status = 'FAILED' WHERE uk_date = ? AND status != 'SENT'",
                (uk_date,),
            )

    async def get_weekly_review(self, week_key: str) -> dict[str, Any] | None:
        """Return weekly_reviews record by ISO week key YYYY-Www."""
        async with self.db.read_conn() as conn:
            row = conn.execute("SELECT * FROM weekly_reviews WHERE week_key = ?", (week_key,)).fetchone()
        return dict(row) if row else None

    async def get_latest_weekly(self) -> dict[str, Any] | None:
        """Return the newest weekly review."""
        async with self.db.read_conn() as conn:
            row = conn.execute("SELECT * FROM weekly_reviews ORDER BY week_key DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    async def get_latest_unsent_weekly(self) -> dict[str, Any] | None:
        """Return the newest weekly review that still needs Telegram delivery."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM weekly_reviews
                WHERE telegram_sent_at_ms IS NULL
                ORDER BY week_key DESC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    async def get_previous_weekly(self, week_key: str) -> dict[str, Any] | None:
        """Return the newest review before a week that kept its structured content."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM weekly_reviews WHERE week_key < ? AND review_json IS NOT NULL ORDER BY week_key DESC LIMIT 1",
                (week_key,)).fetchone()
        return dict(row) if row else None

    async def save_weekly_review(
        self, *, week_key: str, item_count: int, review_markdown: str, archive_path: str,
        telegram_chunks: list[str], review: dict[str, Any] | None = None, html_archive_path: str | None = None,
        created_at_ms: int | None = None,
    ) -> None:
        """Store a finished review; one that is already on its way to the reader is left alone."""
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO weekly_reviews (
                    week_key, item_count, review_markdown, archive_path, telegram_chunks_json, review_json,
                    html_archive_path, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(week_key) DO UPDATE SET
                    item_count = excluded.item_count, review_markdown = excluded.review_markdown,
                    archive_path = excluded.archive_path, telegram_chunks_json = excluded.telegram_chunks_json,
                    review_json = excluded.review_json, html_archive_path = excluded.html_archive_path
                WHERE telegram_sent_at_ms IS NULL AND sent_chunks = 0
                """,
                (
                    week_key, item_count, review_markdown, archive_path, json.dumps(telegram_chunks, ensure_ascii=False),
                    json.dumps(review, ensure_ascii=False) if review else None, html_archive_path,
                    created_at_ms if created_at_ms is not None else now_utc_ms(),
                ),
            )

    async def update_weekly_delivery(
        self, week_key: str, *, sent_chunks: int = 0, doc_sent: bool = False, sent_at_ms: int | None = None
    ) -> None:
        """Record how far the delivery of a review got, so that a retry continues from there."""
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE weekly_reviews SET sent_chunks = MAX(sent_chunks, ?), telegram_doc_sent = MAX(telegram_doc_sent, ?),
                    telegram_sent_at_ms = COALESCE(telegram_sent_at_ms, ?)
                WHERE week_key = ?
                """,
                (int(sent_chunks), int(doc_sent), sent_at_ms, week_key))

    async def log_llm_usage(
        self,
        *,
        uk_date: str,
        stage: str,
        model_name: str,
        prompt_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        latency_ms: int,
        success: bool,
        error_code: str | None,
        created_at_ms: int,
    ) -> None:
        """Record a single LLM call outcome and token counters in llm_usage_logs."""
        async with self.db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO llm_usage_logs (
                    uk_date, stage, model_name, prompt_tokens, cached_tokens,
                    output_tokens, latency_ms, success, error_code, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uk_date,
                    stage,
                    model_name,
                    prompt_tokens,
                    cached_tokens,
                    output_tokens,
                    latency_ms,
                    int(success),
                    error_code,
                    created_at_ms,
                ),
            )

    async def get_usage_since(self, since_ms: int) -> dict[str, int]:
        """Aggregate LLM requests and prompt+output tokens since since_ms (UTC midnight)."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS requests,
                       COALESCE(SUM(prompt_tokens + output_tokens), 0) AS tokens,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cached_tokens), 0) AS cached_tokens
                FROM llm_usage_logs
                WHERE created_at_ms >= ? AND stage != 'tavily_search'
                """,
                (since_ms,),
            ).fetchone()
        assert row is not None
        return {
            "requests": int(row["requests"]),
            "tokens": int(row["tokens"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "cached_tokens": int(row["cached_tokens"]),
        }

    async def get_stage_counts_by_model(self, stage: str, since_ms: int) -> dict[str, int]:
        """Count successful calls grouped by model_name for a stage since since_ms."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT model_name, COUNT(*) AS cnt
                FROM llm_usage_logs
                WHERE created_at_ms >= ? AND stage = ? AND success = 1
                GROUP BY model_name
                """,
                (since_ms, stage),
            ).fetchall()
        return {str(row["model_name"]): int(row["cnt"]) for row in rows}

    async def list_recent_digests(self, since_uk_date: str, limit: int = 7) -> list[dict[str, Any]]:
        """List recent daily digests since since_uk_date ordered newest first."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM digest_runs
                WHERE uk_date >= ?
                ORDER BY uk_date DESC
                LIMIT ?
                """,
                (since_uk_date, limit),
            ).fetchall()
        return [dict(row) for row in rows]
