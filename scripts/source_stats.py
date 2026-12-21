"""Read-only multi-day source and aggregation report for briefings.

Sections: (1) per-source funnel, (2) aggregation distribution for am / pm_deep /
pm_brief, (3) pm_deep enrichment buckets split by topic, top external link domains
and the share of facts_web links matching a local original domain.

Opens SQLite with mode=ro + PRAGMA query_only = ON, so it never mutates data.
    python scripts/source_stats.py [--db PATH] [--days N] [--config PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.digest_stats import _as_int, _entry_ids, open_read_only  # noqa: E402
from src.config import load_app_config  # noqa: E402

DEFAULT_DB = "data/intel_hub.db"
DEFAULT_CONFIG = "config.yaml"
DAY_MS = 86_400_000
_CHUNK_SIZE = 500
_TOP_DOMAINS = 25
_BUCKETS = ("am", "pm_deep", "pm_brief")
_TELEMETRY_FIELDS = (
    "facts_hits",
    "community_tavily_hits",
    "community_hn_hits",
    "expert_hits",
    "community_fallback_used",
)


def _chunks(values: list[int]) -> list[list[int]]:
    return [values[i : i + _CHUNK_SIZE] for i in range(0, len(values), _CHUNK_SIZE)]


def _placeholders(count: int) -> str:
    return ",".join("?" * count)


def _pct(numerator: int, denominator: int) -> float:
    return round(numerator * 100 / denominator, 1) if denominator else 0.0


def _domain(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        host = urlsplit(raw).hostname or ""
    except ValueError:
        return ""
    host = host.lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def _json_list(raw: Any) -> list[Any]:
    try:
        parsed = json.loads(str(raw) if raw is not None else "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _json_dict(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(raw) if raw is not None else "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def load_source_meta(config_path: str | os.PathLike[str]) -> dict[str, dict[str, Any]]:
    """Map configured source_id -> topic/eligible metadata (never hardcodes source ids)."""
    config = load_app_config(Path(config_path))
    return {
        source.source_id: {
            "topic": source.topic_hint,
            "digest_eligible": bool(source.digest_eligible),
        }
        for source in config.sources
    }


def _raw_source_rows(
    conn: sqlite3.Connection, since_ms: int, now_ms: int
) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT r.source_id,
               MAX(r.topic_hint) AS topic_hint,
               COUNT(DISTINCT r.id) AS pull,
               COUNT(DISTINCT CASE WHEN r.status = 'REJECTED' THEN r.id END) AS rejected,
               COUNT(DISTINCT e.id) AS extracted,
               COUNT(DISTINCT CASE WHEN e.importance_score >= 8 THEN e.id END) AS high
        FROM raw_items r LEFT JOIN intel_entries e ON e.raw_item_id = r.id
        WHERE r.ingested_at_ms >= ? AND r.ingested_at_ms <= ?
        GROUP BY r.source_id
        """,
        (since_ms, now_ms),
    ).fetchall()
    return {
        str(row["source_id"]): {
            "topic_hint": str(row["topic_hint"] or ""),
            "pull": int(row["pull"] or 0),
            "rejected": int(row["rejected"] or 0),
            "extracted": int(row["extracted"] or 0),
            "high": int(row["high"] or 0),
        }
        for row in rows
    }


def _source_health(conn: sqlite3.Connection) -> dict[str, int]:
    if "source_health" not in _tables(conn):
        return {}
    rows = conn.execute(
        "SELECT source_id, consecutive_failures FROM source_health"
    ).fetchall()
    return {str(row["source_id"]): _as_int(row["consecutive_failures"]) for row in rows}


def _story_bucket(row: sqlite3.Row) -> str:
    edition = str(row["edition"] or "").strip().lower()
    run_key = str(row["run_key"] or "").strip().lower()
    tier = str(row["tier"] or "deep").strip().lower()
    if edition == "morning" or run_key.endswith("-am"):
        return "am"
    return "pm_brief" if tier == "brief" else "pm_deep"


def _load_stories(
    conn: sqlite3.Connection, since_ms: int, now_ms: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT run_key, edition, tier, topic, entry_ids_json,
               web_sources_json, enrichment_stats_json
        FROM digest_stories
        WHERE created_at_ms >= ? AND created_at_ms <= ?
        """,
        (since_ms, now_ms),
    ).fetchall()
    stories: list[dict[str, Any]] = []
    for row in rows:
        web_sources = [
            item for item in _json_list(row["web_sources_json"]) if isinstance(item, dict)
        ]
        stories.append(
            {
                "bucket": _story_bucket(row),
                "topic": str(row["topic"] or "").strip() or "?",
                "entry_ids": _entry_ids(row["entry_ids_json"]),
                "web_sources": web_sources,
                "stats": _json_dict(row["enrichment_stats_json"]),
            }
        )
    return stories


def _entry_meta(
    conn: sqlite3.Connection, entry_ids: list[int]
) -> dict[int, dict[str, str]]:
    out: dict[int, dict[str, str]] = {}
    for chunk in _chunks(sorted(set(entry_ids))):
        rows = conn.execute(
            "SELECT e.id, r.source_id, r.url FROM intel_entries e "
            f"JOIN raw_items r ON r.id = e.raw_item_id WHERE e.id IN ({_placeholders(len(chunk))})",
            chunk,
        ).fetchall()
        for row in rows:
            out[int(row["id"])] = {
                "source_id": str(row["source_id"] or ""),
                "domain": _domain(row["url"]),
            }
    return out


def _build_source_rows(
    raw_stats: dict[str, dict[str, Any]],
    source_meta: dict[str, dict[str, Any]],
    health: dict[str, int],
    cited: dict[str, dict[str, set[int]]],
    extra_ids: set[str],
) -> list[dict[str, Any]]:
    source_ids = (
        set(raw_stats)
        | set(source_meta)
        | set(health)
        | set(cited)
        | {sid for sid in extra_ids if sid}
    )
    rows: list[dict[str, Any]] = []
    for source_id in sorted(source_ids):
        raw = raw_stats.get(source_id, {})
        meta = source_meta.get(source_id, {})
        buckets = cited.get(source_id, {bucket: set() for bucket in _BUCKETS})
        am = len(buckets.get("am", set()))
        pm_deep = len(buckets.get("pm_deep", set()))
        pm_brief = len(buckets.get("pm_brief", set()))
        total_used = len(
            buckets.get("am", set()) | buckets.get("pm_deep", set()) | buckets.get("pm_brief", set())
        )
        pull = int(raw.get("pull", 0))
        rejected = int(raw.get("rejected", 0))
        eligible = meta.get("digest_eligible")
        rows.append(
            {
                "source_id": source_id,
                "topic": str(meta.get("topic") or raw.get("topic_hint") or "?"),
                "eligible": eligible,
                "elig": "?" if eligible is None else ("Y" if eligible else "N"),
                "pull": pull,
                "rejected": rejected,
                "rej_pct": _pct(rejected, pull),
                "ext": int(raw.get("extracted", 0)),
                "hi8": int(raw.get("high", 0)),
                "am": am,
                "pm_deep": pm_deep,
                "pm_brief": pm_brief,
                "tot_used": total_used,
                "adoption_pct": _pct(total_used, pull),
                "fail": health.get(source_id, 0),
            }
        )
    rows.sort(key=lambda r: (-r["tot_used"], -r["hi8"], -r["pull"], r["source_id"]))
    return rows


def _aggregation_stats(
    stories: list[dict[str, Any]], entry_meta: dict[int, dict[str, str]]
) -> dict[str, dict[str, Any]]:
    raw = {
        bucket: {
            "stories": 0,
            "one": 0,
            "two": 0,
            "three_plus": 0,
            "_sources_sum": 0,
            "_links_sum": 0,
        }
        for bucket in _BUCKETS
    }
    for story in stories:
        local_sources = {
            entry_meta[eid]["source_id"]
            for eid in story["entry_ids"]
            if eid in entry_meta and entry_meta[eid]["source_id"]
        }
        count = len(local_sources)
        bucket = raw[story["bucket"]]
        bucket["stories"] += 1
        if count <= 1:
            bucket["one"] += 1
        elif count == 2:
            bucket["two"] += 1
        else:
            bucket["three_plus"] += 1
        bucket["_sources_sum"] += count
        bucket["_links_sum"] += len(story["web_sources"])
    out: dict[str, dict[str, Any]] = {}
    for name in _BUCKETS:
        bucket = raw[name]
        total = bucket["stories"]
        out[name] = {
            "stories": total,
            "one": bucket["one"],
            "two": bucket["two"],
            "three_plus": bucket["three_plus"],
            "one_pct": _pct(bucket["one"], total),
            "two_pct": _pct(bucket["two"], total),
            "three_plus_pct": _pct(bucket["three_plus"], total),
            "avg_sources": round(bucket["_sources_sum"] / total, 2) if total else 0.0,
            "avg_links": round(bucket["_links_sum"] / total, 2) if total else 0.0,
        }
    return out


def _pm_deep_enrichment(stories: list[dict[str, Any]]) -> dict[str, Any]:
    overall = {
        "stories_total": 0,
        "stories_with_telemetry": 0,
        "facts_hit_stories": 0,
        "expert_hit_stories": 0,
        "community_tavily_stories": 0,
        "community_hn_stories": 0,
        "community_fallback_stories": 0,
        **{f"{field}_total": 0 for field in _TELEMETRY_FIELDS},
    }
    by_topic: dict[str, dict[str, Any]] = {}

    def bucket(topic: str) -> dict[str, Any]:
        return by_topic.setdefault(
            topic,
            {
                "stories_total": 0,
                "stories_with_telemetry": 0,
                "facts_hit_stories": 0,
                "facts_hits": 0,
                "expert_hit_stories": 0,
                "expert_hits": 0,
                "community_tavily_stories": 0,
                "community_tavily_hits": 0,
                "community_hn_stories": 0,
                "community_hn_hits": 0,
                "community_fallback_stories": 0,
            },
        )

    for story in stories:
        if story["bucket"] != "pm_deep":
            continue
        topic_bucket = bucket(story["topic"])
        overall["stories_total"] += 1
        topic_bucket["stories_total"] += 1
        stats = story["stats"]
        if not stats:
            continue
        overall["stories_with_telemetry"] += 1
        topic_bucket["stories_with_telemetry"] += 1
        facts = max(0, _as_int(stats.get("facts_hits")))
        expert = max(0, _as_int(stats.get("expert_hits")))
        tavily = max(0, _as_int(stats.get("community_tavily_hits")))
        hn = max(0, _as_int(stats.get("community_hn_hits")))
        fallback = max(0, _as_int(stats.get("community_fallback_used")))
        overall["facts_hits_total"] += facts
        overall["expert_hits_total"] += expert
        overall["community_tavily_hits_total"] += tavily
        overall["community_hn_hits_total"] += hn
        overall["community_fallback_used_total"] += fallback
        topic_bucket["facts_hits"] += facts
        topic_bucket["expert_hits"] += expert
        topic_bucket["community_tavily_hits"] += tavily
        topic_bucket["community_hn_hits"] += hn
        if facts > 0:
            overall["facts_hit_stories"] += 1
            topic_bucket["facts_hit_stories"] += 1
        if expert > 0:
            overall["expert_hit_stories"] += 1
            topic_bucket["expert_hit_stories"] += 1
        if tavily > 0:
            overall["community_tavily_stories"] += 1
            topic_bucket["community_tavily_stories"] += 1
        if hn > 0:
            overall["community_hn_stories"] += 1
            topic_bucket["community_hn_stories"] += 1
        if fallback > 0:
            overall["community_fallback_stories"] += 1
            topic_bucket["community_fallback_stories"] += 1

    overall["hn_hit_rate_pct"] = _pct(
        overall["community_hn_stories"], overall["stories_with_telemetry"]
    )
    for topic_bucket in by_topic.values():
        topic_bucket["hn_hit_rate_pct"] = _pct(
            topic_bucket["community_hn_stories"], topic_bucket["stories_with_telemetry"]
        )
    return {
        "overall": overall,
        "by_topic": dict(sorted(by_topic.items())),
    }


def _pm_deep_links(
    stories: list[dict[str, Any]], entry_meta: dict[int, dict[str, str]]
) -> dict[str, Any]:
    domain_counts: Counter[str] = Counter()
    total_links = 0
    facts_total = 0
    facts_same = 0
    stories_with_facts = 0
    stories_same = 0
    for story in stories:
        if story["bucket"] != "pm_deep":
            continue
        local_domains = {
            entry_meta[eid]["domain"]
            for eid in story["entry_ids"]
            if eid in entry_meta and entry_meta[eid]["domain"]
        }
        story_facts = 0
        story_same = 0
        for source in story["web_sources"]:
            domain = _domain(source.get("url"))
            if not domain:
                continue
            total_links += 1
            domain_counts[domain] += 1
            label = str(source.get("label") or "")
            if label.startswith("核实"):
                story_facts += 1
                if domain in local_domains:
                    story_same += 1
        if story_facts:
            stories_with_facts += 1
        if story_same:
            stories_same += 1
        facts_total += story_facts
        facts_same += story_same
    top = sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:_TOP_DOMAINS]
    return {
        "total_links": total_links,
        "top_domains": [{"domain": domain, "count": count} for domain, count in top],
        "facts_links_total": facts_total,
        "facts_links_same_domain": facts_same,
        "facts_same_domain_pct": _pct(facts_same, facts_total),
        "stories_with_facts_links": stories_with_facts,
        "stories_with_same_domain_facts": stories_same,
        "stories_same_domain_pct": _pct(stories_same, stories_with_facts),
    }


def analyze(
    conn: sqlite3.Connection,
    *,
    source_meta: dict[str, dict[str, Any]],
    days: int = 14,
    now_ms: int | None = None,
    db_label: str = "",
) -> dict[str, Any]:
    """Build the full report from an open read-only SQLite connection."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    since = now - max(1, int(days)) * DAY_MS
    raw_stats = _raw_source_rows(conn, since, now)
    health = _source_health(conn)
    stories = _load_stories(conn, since, now)
    entry_ids = sorted({eid for story in stories for eid in story["entry_ids"]})
    entry_meta = _entry_meta(conn, entry_ids)

    cited: dict[str, dict[str, set[int]]] = {}
    for story in stories:
        bucket = story["bucket"]
        for entry_id in story["entry_ids"]:
            source_id = (entry_meta.get(entry_id) or {}).get("source_id", "")
            if not source_id:
                continue
            cited.setdefault(
                source_id, {name: set() for name in _BUCKETS}
            )[bucket].add(entry_id)
    sources = _build_source_rows(
        raw_stats,
        source_meta,
        health,
        cited,
        {meta["source_id"] for meta in entry_meta.values()} - {""},
    )
    return {
        "db": db_label,
        "days": int(days),
        "since_ms": since,
        "now_ms": now,
        "sources": sources,
        "aggregation": _aggregation_stats(stories, entry_meta),
        "pm_deep_enrichment": _pm_deep_enrichment(stories),
        "pm_deep_links": _pm_deep_links(stories, entry_meta),
    }


def _fmt_pct(value: float, denominator: int) -> str:
    return f"{value:.1f}%" if denominator else "—"


def _render_funnel(report: dict[str, Any]) -> list[str]:
    lines = [
        "[1] 分源漏斗",
        "  source_id                   topic      elig   pull  rej%   ext  hi8  am  pmD  pmB  totU 采用率 fail",
    ]
    if not report["sources"]:
        lines.append("  none")
        return lines
    for row in report["sources"]:
        rej = _fmt_pct(row["rej_pct"], row["pull"])
        adoption = _fmt_pct(row["adoption_pct"], row["pull"])
        lines.append(
            f"  {row['source_id']:<27} {row['topic']:<10} {row['elig']:<4} "
            f"{row['pull']:>5} {rej:>5} {row['ext']:>5} {row['hi8']:>4} "
            f"{row['am']:>3} {row['pm_deep']:>4} {row['pm_brief']:>4} "
            f"{row['tot_used']:>5} {adoption:>6} {row['fail']:>4}"
        )
    return lines


def _render_aggregation(report: dict[str, Any]) -> list[str]:
    lines = [
        "[2] 聚合度分布",
        "  bucket     stories   1源     2源    3+源  平均本地源  平均外链",
    ]
    for bucket in _BUCKETS:
        row = report["aggregation"][bucket]
        total = row["stories"]
        lines.append(
            f"  {bucket:<10} {total:>7}  "
            f"{_fmt_pct(row['one_pct'], total):>6} {_fmt_pct(row['two_pct'], total):>6} "
            f"{_fmt_pct(row['three_plus_pct'], total):>6}   "
            f"{row['avg_sources']:>8.2f}  {row['avg_links']:>8.2f}"
        )
    return lines


def _render_enrichment(report: dict[str, Any]) -> list[str]:
    enrichment = report["pm_deep_enrichment"]
    overall = enrichment["overall"]
    total = overall["stories_with_telemetry"]
    lines = [
        "[3] pm_deep 增强分桶",
        f"  stories={overall['stories_total']} telemetry={total}",
        f"  facts={overall['facts_hits_total']} (stories {overall['facts_hit_stories']}/{total}) "
        f"expert={overall['expert_hits_total']} (stories {overall['expert_hit_stories']}/{total}) "
        f"tavily={overall['community_tavily_hits_total']} "
        f"(stories {overall['community_tavily_stories']}/{total}) "
        f"HN={overall['community_hn_hits_total']} "
        f"(stories {overall['community_hn_stories']}/{total}, "
        f"{_fmt_pct(overall['hn_hit_rate_pct'], total)}) "
        f"fallback={overall['community_fallback_used_total']}",
        "  topic            stories  telem  facts  expert  tavily  HN  HN命中率",
    ]
    if not enrichment["by_topic"]:
        lines.append("  none")
        return lines
    for topic, row in enrichment["by_topic"].items():
        lines.append(
            f"  {topic:<15} {row['stories_total']:>7} {row['stories_with_telemetry']:>6} "
            f"{row['facts_hit_stories']:>6} {row['expert_hit_stories']:>7} "
            f"{row['community_tavily_stories']:>7} {row['community_hn_stories']:>3}  "
            f"{_fmt_pct(row['hn_hit_rate_pct'], row['stories_with_telemetry'])}"
        )
    return lines


def _render_links(report: dict[str, Any]) -> list[str]:
    links = report["pm_deep_links"]
    lines = [
        f"  外链合计 {links['total_links']} 条；Top {_TOP_DOMAINS} 域名：",
    ]
    if not links["top_domains"]:
        lines.append("    none")
    for item in links["top_domains"]:
        lines.append(f"    {item['domain']:<32} {item['count']:>5}")
    lines.append(
        "  facts_web 同本地原文域名："
        f"{links['facts_links_same_domain']}/{links['facts_links_total']} 条 "
        f"({_fmt_pct(links['facts_same_domain_pct'], links['facts_links_total'])}); "
        f"故事 {links['stories_with_same_domain_facts']}/{links['stories_with_facts_links']} "
        f"({_fmt_pct(links['stories_same_domain_pct'], links['stories_with_facts_links'])})"
    )
    return lines


def render_text(report: dict[str, Any]) -> str:
    """Render the concise human-readable report."""
    lines = [
        f"Source stats: {report['db']}",
        f"Window: last {report['days']} days (since_ms={report['since_ms']}, now_ms={report['now_ms']})",
        f"Sources: {len(report['sources'])}",
        "",
    ]
    lines.extend(_render_funnel(report))
    lines.append("")
    lines.extend(_render_aggregation(report))
    lines.append("")
    lines.extend(_render_enrichment(report))
    lines.append("")
    lines.extend(_render_links(report))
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
            "Read-only multi-day source funnel, aggregation distribution and "
            "pm_deep enrichment/domain report."
        )
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("INTEL_DB_PATH") or DEFAULT_DB,
        help=f"SQLite path (default: $INTEL_DB_PATH or {DEFAULT_DB})",
    )
    parser.add_argument(
        "--days",
        type=_positive_int,
        default=14,
        help="Trailing window in days (default: 14)",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"YAML config used for topic/digest_eligible metadata (default: {DEFAULT_CONFIG})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not Path(args.db).exists():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 2
    try:
        source_meta = load_source_meta(args.config)
        conn = open_read_only(Path(args.db))
        try:
            report = analyze(
                conn, source_meta=source_meta, days=args.days, db_label=str(args.db)
            )
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
