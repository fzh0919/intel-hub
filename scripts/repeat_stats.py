"""Read-only repetition report for briefings (v0.5.0 observation tool).

Sections: (1) in-issue repeat pairs, (2) cross-issue repeat pairs by transition
(pm->am, am->am, pm->pm; am->pm allowed by design, shown only) classified as
follow_up/stale/new, (3) per-issue trend table (--days N or all issues).

Opens SQLite with mode=ro + PRAGMA query_only = ON, so it never mutates data.
    python scripts/repeat_stats.py [--db PATH] [--days N] [--explain] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.story_match import (  # noqa: E402
    entity_tokens,
    headline_ratio,
    is_same_event,
    previous_issue_key,
)

DEFAULT_DB = "data/intel_hub.db"
TRANSITIONS = ("pm->am", "am->am", "pm->pm", "am->pm")
FAULT_TRANSITIONS = frozenset({"pm->am", "am->am", "pm->pm"})
ALLOWED_TRANSITION = "am->pm"
_SUFFIX_RANK = {"am": 0, "pm": 1}
_CHUNK_SIZE = 500


def open_read_only(db_path: str | os.PathLike[str]) -> sqlite3.Connection:
    """Open an existing SQLite file strictly read-only; never create or migrate it."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _chunks(values: list[int]) -> list[list[int]]:
    return [values[i : i + _CHUNK_SIZE] for i in range(0, len(values), _CHUNK_SIZE)]


def _placeholders(count: int) -> str:
    return ",".join("?" * count)


def _parse_entry_ids(raw: Any, ref: str) -> list[int]:
    """Parse entry_ids_json; malformed payloads fail loudly instead of skewing age checks."""
    try:
        parsed = json.loads(str(raw) if raw is not None else "[]")
    except ValueError as exc:
        raise ValueError(f"invalid entry_ids_json for {ref}: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError(f"entry_ids_json for {ref} is not a list")
    out: list[int] = []
    for item in parsed:
        try:
            value = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid entry id {item!r} for {ref}") from exc
        if value not in out:
            out.append(value)
    return out


def _load_entry_published(conn: sqlite3.Connection, entry_ids: list[int]) -> dict[int, int]:
    out: dict[int, int] = {}
    for chunk in _chunks(sorted(set(entry_ids))):
        rows = conn.execute(
            f"SELECT id, published_at_ms FROM intel_entries WHERE id IN ({_placeholders(len(chunk))})",
            chunk,
        ).fetchall()
        for row in rows:
            out[int(row["id"])] = int(row["published_at_ms"])
    return out


def _load_entry_entities(
    conn: sqlite3.Connection, entry_ids: list[int]
) -> dict[int, list[tuple[str, str]]]:
    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "item_entities" not in tables:
        return {}
    out: dict[int, list[tuple[str, str]]] = {}
    for chunk in _chunks(sorted(set(entry_ids))):
        rows = conn.execute(
            "SELECT intel_entry_id, canonical_id, display_name FROM item_entities "
            f"WHERE intel_entry_id IN ({_placeholders(len(chunk))})",
            chunk,
        ).fetchall()
        for row in rows:
            out.setdefault(int(row["intel_entry_id"]), []).append(
                (str(row["canonical_id"] or ""), str(row["display_name"] or ""))
            )
    return out


def _story_entities(
    entry_ids: list[int], entity_map: dict[int, list[tuple[str, str]]]
) -> list[dict[str, str]]:
    """Aggregate unique entities by entry frequency, keeping canonical id + display name."""
    counts: Counter[tuple[str, str]] = Counter()
    for entry_id in entry_ids:
        seen: set[tuple[str, str]] = set()
        for canonical, display in entity_map.get(entry_id, []):
            pair = (canonical.strip(), display.strip())
            if (pair[0] or pair[1]) and pair not in seen:
                seen.add(pair)
                counts[pair] += 1
    ranked = sorted(counts, key=lambda p: (-counts[p], p[0].lower(), p[1].lower()))
    return [{"canonical_id": canonical, "display_name": display} for canonical, display in ranked]


def _story_code_key(code: str) -> tuple[int, str]:
    digits = "".join(ch for ch in code if ch.isdigit())
    return (int(digits) if digits else 10**9, code)


def _run_suffix(run_key: str) -> str:
    lower = run_key.lower()
    return "am" if lower.endswith("-am") else "pm" if lower.endswith("-pm") else ""


def _story_sort_key(story: dict[str, Any]) -> tuple[str, int, str, tuple[int, str]]:
    suffix = _run_suffix(story["run_key"])
    return (
        story["uk_date"] or story["run_key"][:10],
        _SUFFIX_RANK.get(suffix, 9),
        story["run_key"],
        _story_code_key(story["story_code"]),
    )


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def load_stories(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Load digest stories plus entry publication timestamps and aggregated entities."""
    cols = _columns(conn, "digest_stories")
    if not cols:
        raise sqlite3.OperationalError("table digest_stories not found")
    tier_expr = "tier" if "tier" in cols else "'deep' AS tier"
    follow_expr = "follow_up_of" if "follow_up_of" in cols else "'' AS follow_up_of"
    major_expr = "major_turn" if "major_turn" in cols else "0 AS major_turn"
    rows = conn.execute(
        f"""
        SELECT run_key, uk_date, edition, story_code, topic, storyline_key, headline,
               entry_ids_json, created_at_ms, {tier_expr}, {follow_expr}, {major_expr}
        FROM digest_stories
        """
    ).fetchall()
    parsed: list[tuple[sqlite3.Row, list[int]]] = []
    all_entry_ids: list[int] = []
    for row in rows:
        entry_ids = _parse_entry_ids(
            row["entry_ids_json"], f"{row['run_key']}:{row['story_code']}"
        )
        all_entry_ids.extend(entry_ids)
        parsed.append((row, entry_ids))
    published = _load_entry_published(conn, all_entry_ids)
    entity_map = _load_entry_entities(conn, all_entry_ids)
    stories: list[dict[str, Any]] = []
    for row, entry_ids in parsed:
        run_key = str(row["run_key"] or "").strip()
        code = str(row["story_code"] or "").strip()
        stories.append(
            {
                "ref": f"{run_key}:{code}",
                "run_key": run_key,
                "uk_date": str(row["uk_date"] or "").strip(),
                "edition": str(row["edition"] or "").strip().lower(),
                "story_code": code,
                "topic": str(row["topic"] or "").strip(),
                "headline": str(row["headline"] or ""),
                "storyline_key": str(row["storyline_key"] or "").strip(),
                "tier": str(row["tier"] or "deep").strip().lower(),
                "follow_up_of": str(row["follow_up_of"] or "").strip(),
                "major_turn": bool(row["major_turn"]),
                "created_at_ms": int(row["created_at_ms"] or 0),
                "entry_ids": entry_ids,
                "entry_published_ms": {eid: published[eid] for eid in entry_ids if eid in published},
                "entities": _story_entities(entry_ids, entity_map),
            }
        )
    stories.sort(key=_story_sort_key)
    return stories


def _match_signals(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    shared = entity_tokens(a.get("entities")) & entity_tokens(b.get("entities"))
    key_a = str(a.get("storyline_key") or "").strip().lower()
    key_b = str(b.get("storyline_key") or "").strip().lower()
    return {
        "headline_ratio": headline_ratio(str(a.get("headline") or ""), str(b.get("headline") or "")),
        "storyline_key_match": bool(key_a and key_a == key_b),
        "shared_entities": sorted(shared),
    }


def _in_issue_pair(run_key: str, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_key": run_key,
        "a_ref": a["ref"],
        "b_ref": b["ref"],
        "a_headline": a["headline"],
        "b_headline": b["headline"],
        "a_topic": a["topic"],
        "b_topic": b["topic"],
        "same_topic": a["topic"] == b["topic"],
        "signals": _match_signals(a, b),
    }


def _group_by_run(stories: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for story in stories:
        groups.setdefault(story["run_key"], []).append(story)
    return groups


def find_in_issue_pairs(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return every strictly matching story pair within the same run_key."""
    groups = _group_by_run(stories)
    pairs: list[dict[str, Any]] = []
    for run_key in sorted(groups):
        group = sorted(groups[run_key], key=lambda s: _story_code_key(s["story_code"]))
        for i, a in enumerate(group):
            for b in group[i + 1 :]:
                if is_same_event(a, b):
                    pairs.append(_in_issue_pair(run_key, a, b))
    return pairs


def _target_published(target: dict[str, Any]) -> list[int | None]:
    published = target.get("entry_published_ms") or {}
    return [published.get(entry_id) for entry_id in target.get("entry_ids", [])]


def _all_before(published: list[int | None], cutoff_ms: int) -> bool:
    return bool(published) and all(ts is not None and int(ts) < cutoff_ms for ts in published)


def classify_cross_pair(source: dict[str, Any], target: dict[str, Any]) -> str:
    """Classify a matched source->target repeat as follow_up, stale or new."""
    follow = str(target.get("follow_up_of") or "").strip().lower()
    if follow and follow == str(source.get("ref") or "").strip().lower():
        return "follow_up"
    if _all_before(_target_published(target), int(source.get("created_at_ms") or 0)):
        return "stale"
    return "new"


def _cross_pair(transition: str, source: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    published = _target_published(target)
    source_created = int(source.get("created_at_ms") or 0)
    return {
        "transition": transition,
        "kind": classify_cross_pair(source, target),
        "allowed_by_design": transition == ALLOWED_TRANSITION,
        "source_ref": source["ref"],
        "target_ref": target["ref"],
        "source_run_key": source["run_key"],
        "target_run_key": target["run_key"],
        "source_headline": source["headline"],
        "target_headline": target["headline"],
        "source_topic": source["topic"],
        "target_topic": target["topic"],
        "target_tier": target["tier"],
        "target_major_turn": target["major_turn"],
        "follow_up_of": target["follow_up_of"],
        "source_created_at_ms": source_created,
        "target_created_at_ms": int(target.get("created_at_ms") or 0),
        "target_entries_published_at_ms": published,
        "all_target_entries_before_source": _all_before(published, source_created),
        "signals": _match_signals(source, target),
    }


def _issue_meta(story: dict[str, Any]) -> tuple[str, str]:
    return story["uk_date"] or story["run_key"][:10], _run_suffix(story["run_key"])


def _source_issue_keys(uk_date: str, suffix: str) -> tuple[tuple[str, str], ...]:
    if suffix == "am":
        return (
            (previous_issue_key(uk_date, "pm"), "pm->am"),
            (previous_issue_key(uk_date, "am"), "am->am"),
        )
    return (
        (previous_issue_key(uk_date, "pm"), "pm->pm"),
        (f"{uk_date}-am", "am->pm"),
    )


def _ordered_issue_keys(
    groups: dict[str, list[dict[str, Any]]], meta: dict[str, tuple[str, str]]
) -> list[str]:
    return sorted(groups, key=lambda key: (meta[key][0], _SUFFIX_RANK.get(meta[key][1], 9), key))


def find_cross_issue_pairs(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare each issue with calendar-adjacent earlier issues and classify matches."""
    groups = _group_by_run(stories)
    meta = {key: _issue_meta(group[0]) for key, group in groups.items()}
    pairs: list[dict[str, Any]] = []
    for target_key in _ordered_issue_keys(groups, meta):
        uk_date, suffix = meta[target_key]
        if suffix not in ("am", "pm") or not uk_date:
            continue
        targets = sorted(groups[target_key], key=lambda s: _story_code_key(s["story_code"]))
        for source_key, transition in _source_issue_keys(uk_date, suffix):
            if source_key not in groups:
                continue
            sources = sorted(groups[source_key], key=lambda s: _story_code_key(s["story_code"]))
            for target in targets:
                for source in sources:
                    if is_same_event(source, target):
                        pairs.append(_cross_pair(transition, source, target))
    return pairs


def build_trend(
    stories: list[dict[str, Any]],
    in_pairs: list[dict[str, Any]],
    cross_pairs: list[dict[str, Any]],
    *,
    days: int | None = None,
) -> dict[str, Any]:
    """Per-issue trend rows; window = N calendar days ending at newest issue date (inclusive)."""
    groups = _group_by_run(stories)
    meta = {key: _issue_meta(group[0]) for key, group in groups.items()}
    ordered = _ordered_issue_keys(groups, meta)
    issue_dates = [meta[key][0] for key in ordered if meta[key][0]]
    anchor = max(issue_dates) if issue_dates else None
    cutoff = None
    if days is not None and anchor:
        cutoff = (date.fromisoformat(anchor) - timedelta(days=days - 1)).isoformat()
    in_counts = Counter(pair["run_key"] for pair in in_pairs)
    fault_counts: dict[str, Counter[str]] = {}
    allowed_counts: Counter[str] = Counter()
    for pair in cross_pairs:
        target_key = pair["target_run_key"]
        if pair["transition"] in FAULT_TRANSITIONS:
            fault_counts.setdefault(target_key, Counter())[pair["kind"]] += 1
        else:
            allowed_counts[target_key] += 1
    rows: list[dict[str, Any]] = []
    for run_key in ordered:
        uk_date = meta[run_key][0]
        if cutoff is not None and (not uk_date or uk_date < cutoff):
            continue
        kinds = fault_counts.get(run_key, Counter())
        rows.append(
            {
                "run_key": run_key,
                "uk_date": uk_date,
                "stories": len(groups[run_key]),
                "in_issue_repeats": in_counts.get(run_key, 0),
                "stale": kinds.get("stale", 0),
                "follow_up": kinds.get("follow_up", 0),
                "new": kinds.get("new", 0),
                "allowed_am_pm": allowed_counts.get(run_key, 0),
            }
        )
    return {"days": days, "anchor_date": anchor, "cutoff_date": cutoff, "rows": rows}


def analyze(
    conn: sqlite3.Connection, *, days: int | None = None, db_label: str = ""
) -> dict[str, Any]:
    """Build the full report from an open read-only SQLite connection."""
    stories = load_stories(conn)
    in_pairs = find_in_issue_pairs(stories)
    cross_pairs = find_cross_issue_pairs(stories)
    counts: dict[str, dict[str, Any]] = {
        transition: {
            "matched": 0,
            "follow_up": 0,
            "stale": 0,
            "new": 0,
            "allowed_by_design": transition == ALLOWED_TRANSITION,
        }
        for transition in TRANSITIONS
    }
    for pair in cross_pairs:
        bucket = counts[pair["transition"]]
        bucket["matched"] += 1
        bucket[pair["kind"]] += 1
    fault_stale = sum(counts[t]["stale"] for t in FAULT_TRANSITIONS)
    return {
        "db": db_label,
        "stories_total": len(stories),
        "issues_total": len({story["run_key"] for story in stories}),
        "in_issue": {"count": len(in_pairs), "pairs": in_pairs},
        "cross_issue": {
            "total": len(cross_pairs),
            "fault_stale_total": fault_stale,
            "counts": counts,
            "pairs": cross_pairs,
        },
        "trend": build_trend(stories, in_pairs, cross_pairs, days=days),
    }


def build_report(db_path: str | os.PathLike[str], *, days: int | None = None) -> dict[str, Any]:
    """Open the database read-only, build the report, and always close the connection."""
    conn = open_read_only(db_path)
    try:
        return analyze(conn, days=days, db_label=str(db_path))
    finally:
        conn.close()


def _format_signals(signals: dict[str, Any]) -> str:
    return (
        f"headline_ratio={signals['headline_ratio']:.3f} "
        f"storyline_key_match={signals['storyline_key_match']} "
        f"shared_entities={signals['shared_entities']}"
    )


def _render_cross_pairs(pairs: list[dict[str, Any]], explain: bool) -> list[str]:
    lines: list[str] = []
    for pair in pairs:
        lines.append(
            f"  - [{pair['kind']}] {pair['transition']} {pair['source_ref']} "
            f"[{pair['source_topic']}] '{pair['source_headline']}' -> "
            f"{pair['target_ref']} [{pair['target_topic']}] '{pair['target_headline']}'"
        )
        if explain:
            lines.append(f"      signals: {_format_signals(pair['signals'])}")
            lines.append(
                f"      evidence: follow_up_of={pair['follow_up_of']!r} "
                f"source_created_at_ms={pair['source_created_at_ms']} "
                f"target_created_at_ms={pair['target_created_at_ms']} "
                f"target_entries_published_at_ms={pair['target_entries_published_at_ms']} "
                f"all_target_entries_before_source={pair['all_target_entries_before_source']} "
                f"allowed_by_design={pair['allowed_by_design']}"
            )
    return lines


def _render_in_issue(report: dict[str, Any], explain: bool) -> list[str]:
    section = report["in_issue"]
    lines = [f"[1] In-issue repeat pairs: {section['count']}"]
    if not section["pairs"]:
        lines.append("  none")
    for pair in section["pairs"]:
        lines.append(
            f"  - {pair['run_key']} {pair['a_ref']} [{pair['a_topic']}] '{pair['a_headline']}' "
            f"<-> {pair['b_ref']} [{pair['b_topic']}] '{pair['b_headline']}' "
            f"same_topic={pair['same_topic']}"
        )
        if explain:
            lines.append(f"      signals: {_format_signals(pair['signals'])}")
    return lines


def _render_cross_section(report: dict[str, Any], explain: bool) -> list[str]:
    section = report["cross_issue"]
    lines = [
        f"[2] Cross-issue repeat pairs: total={section['total']} "
        f"fault_stale={section['fault_stale_total']}"
    ]
    for transition in TRANSITIONS:
        bucket = section["counts"][transition]
        note = "allowed by design, shown only" if bucket["allowed_by_design"] else "fault"
        lines.append(
            f"  {transition}: matched={bucket['matched']} follow_up={bucket['follow_up']} "
            f"stale={bucket['stale']} new={bucket['new']} ({note})"
        )
    if not section["pairs"]:
        lines.append("  none")
    lines.extend(_render_cross_pairs(section["pairs"], explain))
    return lines


def _render_trend(report: dict[str, Any]) -> list[str]:
    trend = report["trend"]
    label = f"last {trend['days']} days" if trend["days"] is not None else "all issues"
    lines = [f"[3] Trend ({label}) anchor={trend['anchor_date']} cutoff={trend['cutoff_date']}"]
    if not trend["rows"]:
        lines.append("  none")
        return lines
    lines.append("  run_key          stories  in_issue  stale  follow_up  new  allowed_am_pm")
    for row in trend["rows"]:
        lines.append(
            f"  {row['run_key']:<16} {row['stories']:>7} {row['in_issue_repeats']:>9} "
            f"{row['stale']:>6} {row['follow_up']:>10} {row['new']:>4} {row['allowed_am_pm']:>13}"
        )
    return lines


def render_text(report: dict[str, Any], *, explain: bool = False) -> str:
    """Render the concise human-readable report (with optional per-pair signals)."""
    lines = [
        f"Repeat stats: {report['db']}",
        f"Stories: {report['stories_total']} in {report['issues_total']} issues",
        "",
    ]
    lines.extend(_render_in_issue(report, explain))
    lines.append("")
    lines.extend(_render_cross_section(report, explain))
    lines.append("")
    lines.extend(_render_trend(report))
    return "\n".join(lines)


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only repetition report for digest_stories: in-issue repeats, "
            "cross-issue follow_up/stale/new pairs, and a per-issue trend table."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Trend window: N calendar days ending at the newest issue date (inclusive); "
            "--days omitted reports every issue. am->pm pairs are allowed by design and "
            "shown only (excluded from fault stale/follow_up/new counts in the trend)."
        ),
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("INTEL_DB_PATH") or DEFAULT_DB,
        help=f"SQLite path (default: $INTEL_DB_PATH or {DEFAULT_DB})",
    )
    parser.add_argument(
        "--days",
        type=_positive_int,
        default=None,
        help="Trend window in calendar days ending at the newest issue date (default: all issues)",
    )
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Print per-pair signals (headline_ratio, shared entities, storyline) and evidence",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print a single JSON object containing all sections and counts",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = build_report(args.db, days=args.days)
    except (FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        print(render_text(report, explain=args.explain))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
