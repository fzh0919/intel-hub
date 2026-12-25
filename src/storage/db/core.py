"""Async-serialized SQLite WAL connection manager and maintenance lifecycle (L1)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from src.common.time_utils import now_utc_ms
from src.storage.backup import create_daily_backup, create_upgrade_backup
from src.storage.db.migrations import LATEST_VERSION, current_version, run_migrations
from src.storage.db.schema import apply_schema, ensure_columns

logger = logging.getLogger(__name__)

_PRAGMA_CACHE_KB = -65536  # 64 MiB per connection
_WAL_TRUNCATE_THRESHOLD_BYTES = 16 * 1024 * 1024
_PRUNE_BATCH_SIZE = 500


class IntelDatabase:
    """Single-writer serialized SQLite WAL database with mode=ro concurrent reads."""

    # ponytail: sync sqlite3 calls run on the asyncio event loop (sub-5ms at single-user scale);
    # if corpus exceeds ~50k rows or read p95 exceeds 50ms, offload reads to per-thread connections via asyncio.to_thread.

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._write_lock = asyncio.Lock()
        self._write_conn: sqlite3.Connection | None = None
        self._read_conn: sqlite3.Connection | None = None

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
            ro_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            rconn = sqlite3.connect(ro_uri, uri=True, isolation_level=None, check_same_thread=False)
            rconn.row_factory = sqlite3.Row
            self._configure_read_conn(rconn)
            self._read_conn = rconn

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

    async def maintenance(self, retention_days: int = 7, *, now_ms: int | None = None) -> dict[str, int]:
        """Batch-prune raw_text older than retention_days (0 disables pruning), run vacuum & checkpoint."""
        pruned_rows = 0
        if retention_days > 0:
            cutoff_ms = (now_ms if now_ms is not None else now_utc_ms()) - retention_days * 86_400_000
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
                            LIMIT ?
                        )
                        """,
                        (cutoff_ms, _PRUNE_BATCH_SIZE),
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
        async with self._write_lock:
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
