"""Consistent online backups with integrity checks, rotation and restore (L1)."""

from __future__ import annotations

import logging
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

KEEP_DAILY = 7
KEEP_WEEKLY = 4
KEEP_BEFORE_UPGRADE = 3
_DAILY_PREFIX = "daily-"
_UPGRADE_PREFIX = "before-upgrade-"
_PAGES_PER_STEP = 2000


class BackupError(RuntimeError):
    """Raised when a backup or restore could not be completed safely."""


def backup_dir_for(db_path: Path) -> Path:
    """Backups live next to the database, on the same mounted volume."""
    return db_path.parent / "backups"


def verify_database(path: Path) -> None:
    """Raise BackupError unless the file is an intact intel-hub database."""
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            result = str(conn.execute("PRAGMA integrity_check(1)").fetchone()[0])
            conn.execute("SELECT 1 FROM raw_items LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise BackupError(f"{path.name} is not a readable intel-hub database: {exc}") from exc
    if result != "ok":
        raise BackupError(f"{path.name} failed its integrity check: {result}")


def _copy_database(source: Path, target: Path) -> None:
    """Copy through SQLite's backup API so that a database in use is still captured consistently."""
    target.parent.mkdir(parents=True, exist_ok=True)
    needed = source.stat().st_size
    if shutil.disk_usage(target.parent).free < needed * 1.2:
        raise BackupError(f"Not enough free disk space for a {needed // 1_048_576} MB copy")
    partial = target.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    try:
        with (
            closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(partial)) as dst,
        ):
            src.backup(dst, pages=_PAGES_PER_STEP, sleep=0.01)
            dst.execute("PRAGMA journal_mode=DELETE")
        verify_database(partial)
        partial.replace(target)
    except sqlite3.Error as exc:
        raise BackupError(f"Backup failed: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)


def _rotate_daily(directory: Path) -> None:
    dated: list[tuple[date, Path]] = []
    for path in directory.glob(f"{_DAILY_PREFIX}*.db"):
        try:
            dated.append((date.fromisoformat(path.stem.removeprefix(_DAILY_PREFIX)), path))
        except ValueError:
            continue
    dated.sort(reverse=True)
    newest_of_week: dict[tuple[int, int], Path] = {}
    for day, path in dated:
        newest_of_week.setdefault(day.isocalendar()[:2], path)
    keep = {path for _, path in dated[:KEEP_DAILY]} | set(list(newest_of_week.values())[:KEEP_WEEKLY + 1])
    for _, path in dated:
        if path not in keep:
            path.unlink(missing_ok=True)


def create_daily_backup(db_path: Path, day: str) -> Path:
    """Create today's backup (once per day) and drop the ones that aged out."""
    directory = backup_dir_for(db_path)
    target = directory / f"{_DAILY_PREFIX}{day}.db"
    if not target.exists():
        _copy_database(db_path, target)
        _rotate_daily(directory)
        logger.info("Database backup created: %s", target.name)
    return target


def create_upgrade_backup(db_path: Path, from_version: int) -> Path:
    """Keep a copy of the database as it was before its contents are migrated."""
    directory = backup_dir_for(db_path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = directory / f"{_UPGRADE_PREFIX}{stamp}-v{from_version}.db"
    _copy_database(db_path, target)
    for old in sorted(directory.glob(f"{_UPGRADE_PREFIX}*.db"), reverse=True)[KEEP_BEFORE_UPGRADE:]:
        old.unlink(missing_ok=True)
    logger.info("Database copy before upgrade: %s", target.name)
    return target


def list_backups(db_path: Path) -> list[Path]:
    """Return available backups, newest first."""
    return sorted(backup_dir_for(db_path).glob("*.db"), key=lambda path: path.stat().st_mtime, reverse=True)


def _require_unused(db_path: Path) -> None:
    """Leaving WAL mode needs sole access, so it fails while any process has the database open."""
    try:
        with closing(sqlite3.connect(db_path, timeout=1.0)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.OperationalError as exc:
        raise BackupError("The database is in use. Stop the service before restoring.") from exc
    except sqlite3.DatabaseError as exc:
        logger.warning("Current database is damaged and will only be set aside: %s", exc)


def restore_backup(db_path: Path, backup: Path) -> Path | None:
    """Replace a stopped service's database; the current one is kept aside and its path returned."""
    verify_database(backup)
    if db_path.exists():
        _require_unused(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    incoming = db_path.with_suffix(".incoming")
    shutil.copyfile(backup, incoming)
    aside: Path | None = None
    if db_path.exists():
        aside = db_path.with_name(f"{db_path.name}.replaced-{datetime.now():%Y%m%d-%H%M%S}")
        db_path.replace(aside)
        # The write-ahead log belongs to the old file and would corrupt the restored one.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                sidecar.replace(Path(f"{aside}{suffix}"))
    incoming.replace(db_path)
    return aside
