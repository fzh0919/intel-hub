"""Async-serialized SQLite WAL connection manager and maintenance lifecycle (L1)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

from src.common.time_utils import now_utc_ms
from src.storage.backup import create_daily_backup, create_upgrade_backup
from src.storage.db.migrations import LATEST_VERSION, current_version, run_migrations
from src.storage.db.schema import apply_schema, ensure_columns

logger = logging.getLogger(__name__)
T = TypeVar("T")

_READER_THREADS = 2
_CITED_TEXT_DAYS = 90
_USAGE_DETAIL_DAYS = 90
_FINGERPRINT_DAYS = 7

_PRAGMA_CACHE_KB = -65536  # 64 MiB per connection
_WAL_TRUNCATE_THRESHOLD_BYTES = 16 * 1024 * 1024
_PRUNE_BATCH_SIZE = 500


def _summarize_old_usage(conn: sqlite3.Connection, before_ms: int) -> None:
    """Replace old per-call usage rows with one row per day, stage and model."""
    conn.execute(
        "INSERT INTO llm_usage_daily SELECT uk_date, stage, model_name, COUNT(*), SUM(success = 0), "
        "SUM(prompt_tokens), SUM(cached_tokens), SUM(output_tokens) FROM llm_usage_logs WHERE created_at_ms < ? "
        "GROUP BY uk_date, stage, model_name ON CONFLICT DO UPDATE SET calls = calls + excluded.calls, "
        "failures = failures + excluded.failures, prompt_tokens = prompt_tokens + excluded.prompt_tokens, "
        "cached_tokens = cached_tokens + excluded.cached_tokens, output_tokens = output_tokens + excluded.output_tokens",
        (before_ms,))
    conn.execute("DELETE FROM llm_usage_logs WHERE created_at_ms < ?", (before_ms,))


class IntelDatabase:
    """Single-writer serialized SQLite WAL database with mode=ro concurrent reads."""

    # Writes and indexed lookups take well under 5 ms and run on the event loop.
    # Searches grow with the archive, so they go through run_read().

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._write_lock = asyncio.Lock()
        self._write_conn: sqlite3.Connection | None = None
        self._read_conn: sqlite3.Connection | None = None
        self._readers = ThreadPoolExecutor(max_workers=_READER_THREADS, thread_name_prefix="intel-hub-read")
        self._thread_state = threading.local()
        self._thread_conns: list[sqlite3.Connection] = []

    async def init(self) -> None:
        """Open WAL write & mode=ro read connections and apply idempotent schema."""
        if self._write_conn is not None:
            return
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        wconn = sqlite3.connect(
            ":memory:" if self._is_memory else str(self.db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        wconn.row_factory = sqlite3.Row
        self._configure_write_conn(wconn)
        try:
            self._backup_before_upgrade(wconn)
        except BaseException:
            wconn.close()
            raise
        wconn.execute("BEGIN IMMEDIATE")
        try:
            apply_schema(wconn)
            ensure_columns(wconn)
            run_migrations(wconn)
        except BaseException:
            wconn.execute("ROLLBACK")
            wconn.close()
            raise
        wconn.execute("COMMIT")
        self._write_conn = wconn

        if self._is_memory:
            self._read_conn = wconn
        else:
            self._read_conn = self._open_read_conn()

    def _open_read_conn(self) -> sqlite3.Connection:
        ro_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self._configure_read_conn(conn)
        return conn

    def _backup_before_upgrade(self, conn: sqlite3.Connection) -> None:
        version = current_version(conn)
        has_data = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'intel_entries'").fetchone()
        if not self._is_memory and has_data and version < LATEST_VERSION:
            create_upgrade_backup(self.db_path, version)

    def _configure_write_conn(self, conn: sqlite3.Connection) -> None:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        if page_count == 0 and not self._is_memory:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute(f"PRAGMA cache_size={_PRAGMA_CACHE_KB}")
        conn.execute("PRAGMA wal_autocheckpoint=1000")

    def _configure_read_conn(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute(f"PRAGMA cache_size={_PRAGMA_CACHE_KB}")

    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[sqlite3.Connection]:
        """Acquire exclusive write lock and execute an atomic BEGIN IMMEDIATE transaction."""
        if self._write_conn is None:
            raise RuntimeError("IntelDatabase.init() must be called before write_tx()")
        async with self._write_lock:
            self._write_conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._write_conn
            except BaseException:
                self._write_conn.execute("ROLLBACK")
                raise
            else:
                self._write_conn.execute("COMMIT")

    @asynccontextmanager
    async def read_conn(self) -> AsyncIterator[sqlite3.Connection]:
        """Yield the read-only SQLite connection without acquiring the write lock."""
        if self._read_conn is None:
            raise RuntimeError("IntelDatabase.init() must be called before read_conn()")
        yield self._read_conn

    async def run_read(self, query: Callable[[sqlite3.Connection], T]) -> T:
        """Run a potentially slow query on a worker thread, so the event loop stays responsive."""
        if self._read_conn is None:
            raise RuntimeError("IntelDatabase.init() must be called before run_read()")
        if self._is_memory:
            return query(self._read_conn)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._readers, self._read_in_thread, query)

    def _read_in_thread(self, query: Callable[[sqlite3.Connection], T]) -> T:
        conn = getattr(self._thread_state, "conn", None)
        if conn is None:
            conn = self._open_read_conn()
            self._thread_state.conn = conn
            self._thread_conns.append(conn)
        return query(conn)

    async def maintenance(self, retention_days: int = 7, *, now_ms: int | None = None) -> dict[str, int]:
        """Clear texts older than retention_days (0 keeps them all), then compact the database.

        Texts behind a briefing item are kept longer, so that it can still be asked about.
        """
        pruned_rows = 0
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        async with self.write_tx() as conn:
            conn.execute("DELETE FROM text_fingerprints WHERE created_at_ms < ?", (ts_ms - _FINGERPRINT_DAYS * 86_400_000,))
            conn.execute(
                "DELETE FROM app_state WHERE key LIKE 'draft:%' AND updated_at_ms < ?", (ts_ms - 86_400_000,))
            conn.execute(
                "DELETE FROM app_state WHERE key LIKE 'alert:%' AND updated_at_ms < ?", (ts_ms - 7 * 86_400_000,))
            conn.execute("DELETE FROM preferences WHERE until_ms < ?", (ts_ms,))
            _summarize_old_usage(conn, ts_ms - _USAGE_DETAIL_DAYS * 86_400_000)
        if retention_days > 0:
            cutoff_ms = ts_ms - retention_days * 86_400_000
            cited_cutoff_ms = ts_ms - max(retention_days, _CITED_TEXT_DAYS) * 86_400_000
            while True:
                async with self.write_tx() as conn:
                    cur = conn.execute(
                        """
                        UPDATE raw_items
                        SET raw_text = NULL
                        WHERE id IN (
                            SELECT id FROM raw_items
                            WHERE raw_text IS NOT NULL
                              AND ingested_at_ms < ?
                              AND status IN ('EXTRACTED', 'REJECTED', 'FAILED')
                              AND (ingested_at_ms < ? OR NOT EXISTS (
                                  SELECT 1 FROM intel_entries e
                                  WHERE e.raw_item_id = raw_items.id AND e.digest_id IS NOT NULL))
                            LIMIT ?
                        )
                        """,
                        (cutoff_ms, cited_cutoff_ms, _PRUNE_BATCH_SIZE),
                    )
                    batch = cur.rowcount
                pruned_rows += batch
                if batch < _PRUNE_BATCH_SIZE:
                    break
                await asyncio.sleep(0)

        checkpoint_mode = "PASSIVE"
        if not self._is_memory:
            wal_path = Path(f"{self.db_path}-wal")
            if wal_path.exists() and wal_path.stat().st_size > _WAL_TRUNCATE_THRESHOLD_BYTES:
                checkpoint_mode = "TRUNCATE"

        async with self._write_lock:
            assert self._write_conn is not None
            self._write_conn.execute("PRAGMA incremental_vacuum(200)")
            row = self._write_conn.execute(f"PRAGMA wal_checkpoint({checkpoint_mode})").fetchone()
            busy = int(row[0]) if row else 0
            pages = int(row[1]) if row else 0

        return {"pruned_rows": pruned_rows, "wal_busy": busy, "wal_pages": pages}

    async def backup(self, day: str) -> Path | None:
        """Create the daily backup in a worker thread, without blocking reads or writes."""
        if self._is_memory:
            return None
        return await asyncio.to_thread(create_daily_backup, self.db_path, day)

    async def db_size_bytes(self) -> int:
        """Return total bytes across main DB file and active WAL/SHM sidecars."""
        if self._is_memory:
            return 0
        total = 0
        for candidate in (self.db_path, Path(f"{self.db_path}-wal"), Path(f"{self.db_path}-shm")):
            if candidate.exists():
                total += candidate.stat().st_size
        return total

    async def ping(self) -> bool:
        """Verify read connection health via SELECT 1."""
        if self._read_conn is None:
            return False
        try:
            async with self.read_conn() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error as exc:
            logger.warning("SQLite ping failed: %s", exc)
            return False

    async def close(self) -> None:
        """Checkpoint WAL cleanly and close SQLite connections."""
        if self._write_conn is None:
            return
        self._readers.shutdown(wait=True)
        async with self._write_lock:
            for conn in self._thread_conns:
                conn.close()
            self._thread_conns.clear()
            if self._read_conn is not None and self._read_conn is not self._write_conn:
                try:
                    self._read_conn.close()
                except sqlite3.Error as exc:
                    logger.warning("Failed closing read connection cleanly: %s", exc)
                self._read_conn = None
            try:
                self._write_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                logger.warning("WAL checkpoint on close failed: %s", exc)
            try:
                self._write_conn.close()
            except sqlite3.Error as exc:
                logger.warning("Failed closing write connection cleanly: %s", exc)
            self._write_conn = None
