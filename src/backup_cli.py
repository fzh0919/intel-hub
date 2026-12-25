"""Command line access to backups: python -m src.backup_cli list|create|restore <file> (L5)."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.config import EnvSettings
from src.healthcheck import check_heartbeat
from src.storage.backup import (
    BackupError,
    backup_dir_for,
    create_daily_backup,
    list_backups,
    restore_backup,
)


def _print_backups(db_path: Path) -> None:
    backups = list_backups(db_path)
    if not backups:
        print(f"还没有备份：{backup_dir_for(db_path)}")
    for path in backups:
        stat = path.stat()
        when = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
        print(f"{when}  {stat.st_size / 1_048_576:8.1f} MB  {path.name}")


def _restore(db_path: Path, name: str, heartbeat: Path, *, force: bool) -> None:
    if check_heartbeat(heartbeat)[0] and not force:
        raise BackupError("服务还在运行。先停掉服务再恢复；确认已停可加 --force。")
    backup = Path(name)
    if not backup.is_file():
        backup = backup_dir_for(db_path) / name
    if not backup.is_file():
        raise BackupError(f"找不到备份 {name}")
    aside = restore_backup(db_path, backup)
    print(f"已恢复 {backup.name}。" + (f"原数据库保留为 {aside.name}。" if aside else ""))


def main(argv: list[str] | None = None) -> int:
    """Run one backup command and return a process exit code."""
    parser = argparse.ArgumentParser(prog="python -m src.backup_cli", description="数据库备份与恢复")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="列出备份")
    commands.add_parser("create", help="立即创建今天的备份")
    restore = commands.add_parser("restore", help="用备份替换数据库（先停服务）")
    restore.add_argument("file", help="list 显示的文件名，或完整路径")
    restore.add_argument("--force", action="store_true", help="跳过服务运行检查")
    args = parser.parse_args(argv)

    settings = EnvSettings()  # type: ignore[call-arg]
    db_path = settings.INTEL_DB_PATH
    try:
        if args.command == "list":
            _print_backups(db_path)
        elif args.command == "create":
            print(f"已备份：{create_daily_backup(db_path, ms_to_uk_date(now_utc_ms()))}")
        else:
            _restore(db_path, args.file, settings.INTEL_HEARTBEAT_PATH, force=args.force)
    except (BackupError, OSError) as exc:
        print(f"未完成：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
