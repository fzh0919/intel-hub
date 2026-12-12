"""One-time migration script for databases created before v0.2.2 (dry-run first).

Cleans up items left under retired topics. A fresh install never needs it.

v0.2.2 removed the `general` / `career` / `uk_life` topics because only `ACTIVE_TOPICS`
are ever rendered, so such items could never reach a brief and sat unassigned forever.
This tool removes the leftover rows; it defaults to a dry run and only touches intel
entries that are not cited by any digest story.

    python scripts/prune_retired_topics.py                 # dry run, prints the plan
    python scripts/prune_retired_topics.py --apply         # deletes the listed rows
    python scripts/prune_retired_topics.py --apply --remap-raw-hints

Run it while the container is stopped (or accept SQLite write-lock contention).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

DEFAULT_DB = "data/intel_hub.db"
RETIRED_TOPICS: tuple[str, ...] = ("general", "career", "uk_life")
FALLBACK_TOPIC = "headlines"


def open_read_write(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"database not found: {path}")
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _cited_entry_ids(conn: sqlite3.Connection) -> set[int]:
    """Entry ids already referenced by a digest story; never delete those."""
    cited: set[int] = set()
    for row in conn.execute("SELECT entry_ids_json FROM digest_stories"):
        for raw in json.loads(row["entry_ids_json"] or "[]"):
            try:
                cited.add(int(raw))
            except (TypeError, ValueError):
                continue
    return cited


def plan_cleanup(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return rows that would be removed (and the ones deliberately kept)."""
    placeholders = ",".join("?" for _ in RETIRED_TOPICS)
    rows = conn.execute(
        f"""
        SELECT e.id, e.topic, e.importance_score, e.digest_id,
               r.source_id, substr(e.title_zh, 1, 60) AS title
        FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id
        WHERE e.topic IN ({placeholders})
        ORDER BY e.topic, e.id
        """,
        RETIRED_TOPICS,
    ).fetchall()
    cited = _cited_entry_ids(conn)
    removable = [dict(r) for r in rows if int(r["id"]) not in cited]
    kept = [dict(r) for r in rows if int(r["id"]) in cited]
    raw_hints = conn.execute(
        f"SELECT COUNT(*) c FROM raw_items WHERE topic_hint IN ({placeholders})", RETIRED_TOPICS
    ).fetchone()["c"]
    return {
        "removable": removable,
        "kept_cited": kept,
        "raw_hint_rows": int(raw_hints),
        "entity_rows": _entity_rows(conn, [int(r["id"]) for r in removable]),
    }


def _entity_rows(conn: sqlite3.Connection, entry_ids: list[int]) -> int:
    if not entry_ids:
        return 0
    total = 0
    for idx in range(0, len(entry_ids), 500):
        chunk = entry_ids[idx : idx + 500]
        placeholders = ",".join("?" for _ in chunk)
        total += int(
            conn.execute(
                f"SELECT COUNT(*) c FROM item_entities WHERE intel_entry_id IN ({placeholders})", chunk
            ).fetchone()["c"]
        )
    return total


def apply_cleanup(conn: sqlite3.Connection, entry_ids: list[int], *, remap_raw_hints: bool) -> dict[str, int]:
    """Delete the given entries (cascading entities) and optionally remap raw hints."""
    deleted = 0
    with conn:
        for idx in range(0, len(entry_ids), 500):
            chunk = entry_ids[idx : idx + 500]
            placeholders = ",".join("?" for _ in chunk)
            deleted += int(conn.execute(
                f"DELETE FROM intel_entries WHERE id IN ({placeholders})", chunk
            ).rowcount)
        remapped = 0
        if remap_raw_hints:
            placeholders = ",".join("?" for _ in RETIRED_TOPICS)
            remapped = int(conn.execute(
                f"UPDATE raw_items SET topic_hint = ? WHERE topic_hint IN ({placeholders})",
                (FALLBACK_TOPIC, *RETIRED_TOPICS),
            ).rowcount)
    return {"deleted": deleted, "remapped_raw_hints": remapped if remap_raw_hints else 0}


def _render(plan: dict[str, Any]) -> str:
    lines = [f"retired topics: {', '.join(RETIRED_TOPICS)}",
             f"removable entries: {len(plan['removable'])}",
             f"kept (cited by a digest): {len(plan['kept_cited'])}",
             f"cascading item_entities rows: {plan['entity_rows']}",
             f"raw_items rows with retired topic_hint: {plan['raw_hint_rows']} (only remapped with --remap-raw-hints)"]
    for row in plan["removable"]:
        lines.append(f"  - #{row['id']} [{row['topic']}] score={row['importance_score']} "
                     f"src={row['source_id']} {row['title']}")
    for row in plan["kept_cited"]:
        lines.append(f"  ! kept #{row['id']} [{row['topic']}] cited by digest {row['digest_id']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prune intel entries left under retired topics")
    parser.add_argument("--db", default=os.environ.get("INTEL_DB_PATH") or DEFAULT_DB)
    parser.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    parser.add_argument("--remap-raw-hints", action="store_true",
                        help="also rewrite raw_items.topic_hint to 'headlines'")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    conn = open_read_write(Path(args.db))
    try:
        plan = plan_cleanup(conn)
        if not args.apply:
            payload = {"dry_run": True, **plan}
            print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else _render(plan))
            print("\n(dry run — re-run with --apply to delete)")
            return 0
        entry_ids = [int(r["id"]) for r in plan["removable"]]
        result = apply_cleanup(conn, entry_ids, remap_raw_hints=args.remap_raw_hints)
        payload = {"dry_run": False, **result, "kept_cited": len(plan["kept_cited"])}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json
              else f"deleted {result['deleted']} entries, remapped {result['remapped_raw_hints']} raw hints")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
