"""Read-only conversion report for a digest run (ops diagnostics, not runtime code).

Answers "how much of what we pulled actually reached the briefing" without touching the
write lock or any secret:

    INTEL_DB_PATH=data/intel_hub.db python scripts/digest_stats.py
    python scripts/digest_stats.py --date 2026-12-07-pm --json
    docker exec intel-hub python scripts/digest_stats.py --json

Opens the SQLite file with ``mode=ro`` + ``PRAGMA query_only`` so it can never mutate data.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB = "data/intel_hub.db"
DAY_MS = 86_400_000

# Proxy for "one event": topic + UTC day + primary entity (falls back to the title head).
# Real event clustering (story_cluster_key) is not populated yet, so this only estimates
# how much of the pool is the same story reported by several sources.
_ENTITY_KEY_SQL = """
    topic || '|' || (extracted_at_ms / 86400000) || '|' || COALESCE(
        NULLIF(lower(trim(substr(trim(entities_text), 1,
            CASE WHEN instr(trim(entities_text), ' ') > 0
                 THEN instr(trim(entities_text), ' ') - 1 ELSE 40 END))), ''),
        lower(substr(title_zh, 1, 12)))
"""


def _iso_utc(ms: int | None) -> str:
    if not ms:
        return "?"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def open_read_only(path: Path) -> sqlite3.Connection:
    """Open an existing SQLite file strictly read-only; never create or migrate it."""
    if not path.exists():
        raise SystemExit(f"database not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


def _select_run(conn: sqlite3.Connection, run_key: str | None) -> sqlite3.Row:
    if run_key:
        row = conn.execute("SELECT * FROM digest_runs WHERE uk_date = ?", (run_key,)).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM digest_runs WHERE status IN ('SYNTHESIZED', 'SENT')
            ORDER BY created_at_ms DESC, uk_date DESC LIMIT 1
            """
        ).fetchone()
    if row is None:
        raise SystemExit(f"digest run not found: {run_key or '(latest)'}")
    return row


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Existing column names for ``table`` (legacy DBs predate newer columns)."""
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _window_clause(column: str, since_ms: int, until_ms: int | None) -> tuple[str, tuple[int, ...]]:
    if until_ms is None:
        return "", (since_ms,)
    return f" AND {column} <= ?", (since_ms, until_ms)


def _counts(rows: list[sqlite3.Row]) -> dict[int, int]:
    return {int(r["s"]): int(r["c"]) for r in rows}


def _triage_scores(
    conn: sqlite3.Connection, cols: set[str], ws: int, we: int, now_ms: int
) -> tuple[dict[int, int], dict[int, int], dict[str, dict[int, int]]]:
    """Triage histograms; by-version split covers the trailing 24h for more samples."""
    if "triage_score" not in cols:
        return {}, {}, {}
    version = (
        "COALESCE(triage_prompt_version, 'legacy')"
        if "triage_prompt_version" in cols
        else "'legacy'"
    )

    def hist(since_ms: int, until_ms: int | None) -> dict[int, int]:
        clause, params = _window_clause("ingested_at_ms", since_ms, until_ms)
        return _counts(
            conn.execute(
                f"SELECT triage_score AS s, COUNT(*) AS c FROM raw_items "
                f"WHERE triage_score IS NOT NULL AND ingested_at_ms >= ?{clause} "
                f"GROUP BY triage_score",
                params,
            ).fetchall()
        )

    by_version: dict[str, dict[int, int]] = {}
    for row in conn.execute(
        f"SELECT {version} AS grp, triage_score AS s, COUNT(*) AS c FROM raw_items "
        f"WHERE triage_score IS NOT NULL AND ingested_at_ms >= ? GROUP BY grp, triage_score",
        (now_ms - DAY_MS,),
    ).fetchall():
        by_version.setdefault(str(row["grp"]), {})[int(row["s"])] = int(row["c"])
    return hist(ws, we), hist(now_ms - DAY_MS, None), by_version


def _extraction_by_version(conn: sqlite3.Connection, now_ms: int) -> dict[str, dict[int, int]]:
    """Extraction histogram split by ``prompt_version`` over the trailing 24h."""
    by_version: dict[str, dict[int, int]] = {}
    for row in conn.execute(
        "SELECT prompt_version AS grp, importance_score AS s, COUNT(*) AS c "
        "FROM intel_entries WHERE extracted_at_ms >= ? GROUP BY grp, s",
        (now_ms - DAY_MS,),
    ).fetchall():
        by_version.setdefault(str(row["grp"]), {})[int(row["s"])] = int(row["c"])
    return by_version


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _enrichment_summary(stories: list[sqlite3.Row], has_stats: bool) -> dict[str, int]:
    """Aggregate per-story ``enrichment_stats_json`` telemetry for one digest run."""
    out = {
        "stories_total": len(stories),
        "stories_with_telemetry": 0,
        "stories_with_community": 0,
        "facts_hits": 0,
        "community_tavily_hits": 0,
        "community_hn_hits": 0,
        "expert_hits": 0,
        "community_fallback_used": 0,
    }
    if not has_stats:
        return out
    for story in stories:
        raw = story["enrichment_stats_json"]
        if not raw:
            continue
        try:
            stats = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(stats, dict) or not stats:
            continue
        out["stories_with_telemetry"] += 1
        tavily = _as_int(stats.get("community_tavily_hits"))
        hn = _as_int(stats.get("community_hn_hits"))
        out["community_tavily_hits"] += tavily
        out["community_hn_hits"] += hn
        out["facts_hits"] += _as_int(stats.get("facts_hits"))
        out["expert_hits"] += _as_int(stats.get("expert_hits"))
        out["community_fallback_used"] += _as_int(stats.get("community_fallback_used"))
        if tavily + hn > 0:
            out["stories_with_community"] += 1
    return out


def _raw_funnel(conn: sqlite3.Connection, since_ms: int, until_ms: int | None) -> dict[str, int]:
    clause, params = ("", (since_ms,)) if until_ms is None else (" AND ingested_at_ms <= ?", (since_ms, until_ms))
    rows = conn.execute(
        f"SELECT status, COUNT(*) c FROM raw_items WHERE ingested_at_ms >= ?{clause} GROUP BY status",
        params,
    ).fetchall()
    return {str(r["status"]): int(r["c"]) for r in rows}


def _score_histogram(conn: sqlite3.Connection, since_ms: int, until_ms: int | None) -> dict[int, int]:
    clause, params = ("", (since_ms,)) if until_ms is None else (" AND extracted_at_ms <= ?", (since_ms, until_ms))
    rows = conn.execute(
        f"""
        SELECT importance_score s, COUNT(*) c FROM intel_entries
        WHERE extracted_at_ms >= ?{clause} GROUP BY importance_score ORDER BY importance_score
        """,
        params,
    ).fetchall()
    return {int(r["s"]): int(r["c"]) for r in rows}


def _source_rows(
    conn: sqlite3.Connection, run_key: str, since_ms: int, until_ms: int, cited_ids: list[int]
) -> list[dict[str, Any]]:
    # Morning briefs never stamp intel_entries.digest_id, so match cited story entry_ids too.
    if cited_ids:
        placeholders = ",".join("?" for _ in cited_ids)
        used_expr = f"(e.digest_id = ? OR e.id IN ({placeholders}))"
        params: list[Any] = [run_key, *cited_ids, since_ms, until_ms]
    else:
        used_expr = "e.digest_id = ?"
        params = [run_key, since_ms, until_ms]
    rows = conn.execute(
        f"""
        SELECT r.source_type, r.source_id,
               COUNT(DISTINCT r.id) AS pulled,
               COUNT(DISTINCT CASE WHEN r.status = 'REJECTED' THEN r.id END) AS rejected,
               COUNT(DISTINCT e.id) AS extracted,
               COUNT(DISTINCT CASE WHEN e.importance_score >= 8 THEN e.id END) AS high,
               COUNT(DISTINCT CASE WHEN {used_expr} THEN e.id END) AS used
        FROM raw_items r LEFT JOIN intel_entries e ON e.raw_item_id = r.id
        WHERE r.ingested_at_ms BETWEEN ? AND ?
        GROUP BY r.source_type, r.source_id
        ORDER BY used DESC, high DESC, pulled DESC
        """,
        tuple(params),
    ).fetchall()
    return [dict(r) for r in rows]


def _entry_ids(raw: Any) -> list[int]:
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    out: list[int] = []
    for item in parsed if isinstance(parsed, list) else []:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _tier_summary(conn: sqlite3.Connection, stories: list[sqlite3.Row], has_tier: bool) -> dict[str, int]:
    deep = brief = 0
    brief_ids: set[int] = set()
    for story in stories:
        tier = str(story["tier"] or "deep").strip().lower() if has_tier else "deep"
        if tier == "brief":
            brief += 1
            brief_ids.update(_entry_ids(story["entry_ids_json"]))
        else:
            deep += 1
    if not brief_ids:
        sources_in_brief = 0
    else:
        placeholders = ",".join("?" for _ in brief_ids)
        row = conn.execute(
            f"""
            SELECT COUNT(DISTINCT r.source_id) AS c FROM intel_entries e
            JOIN raw_items r ON r.id = e.raw_item_id
            WHERE e.id IN ({placeholders})
            """,
            tuple(sorted(brief_ids)),
        ).fetchone()
        sources_in_brief = int(row["c"]) if row else 0
    return {"deep": deep, "brief": brief, "sources_in_brief": sources_in_brief}


def build_report(
    conn: sqlite3.Connection,
    *,
    run_key: str | None = None,
    min_score: int = 6,
    pool_per_topic: int = 40,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Assemble the conversion report for one digest run plus a trailing 24h snapshot."""
    run = _select_run(conn, run_key)
    key, ws, we = str(run["uk_date"]), int(run["window_start_ms"]), int(run["window_end_ms"])
    now = int(now_ms if now_ms is not None else datetime.now(tz=timezone.utc).timestamp() * 1000)

    story_cols = _columns(conn, "digest_stories")
    has_stats = "enrichment_stats_json" in story_cols
    has_tier = "tier" in story_cols
    stories = conn.execute(
        "SELECT entry_ids_json, web_sources_json"
        + (", enrichment_stats_json" if has_stats else "")
        + (", tier" if has_tier else "")
        + " FROM digest_stories WHERE run_key = ?",
        (key,),
    ).fetchall()
    tiers = _tier_summary(conn, stories, has_tier)
    cited = sorted({int(i) for s in stories for i in json.loads(s["entry_ids_json"] or "[]")})
    web_sources = sum(len(json.loads(s["web_sources_json"] or "[]")) for s in stories)
    enrichment = _enrichment_summary(stories, has_stats)

    raw_window = _raw_funnel(conn, ws, we)
    raw_24h = _raw_funnel(conn, now - DAY_MS, None)
    hist_window = _score_histogram(conn, ws, we)
    hist_24h = _score_histogram(conn, now - DAY_MS, None)
    triage_window, triage_24h, triage_by_version = _triage_scores(
        conn, _columns(conn, "raw_items"), ws, we, now
    )
    extraction_by_version = _extraction_by_version(conn, now)
    entries_window = sum(hist_window.values())
    high_window = sum(c for s, c in hist_window.items() if s >= 8)

    pool = conn.execute(
        f"""
        SELECT topic, COUNT(*) AS candidates FROM intel_entries
        WHERE extracted_at_ms BETWEEN ? AND ?
          AND importance_score >= ? AND (digest_id IS NULL OR digest_id = ?)
        GROUP BY topic
        """,
        (ws, we, int(min_score), key),
    ).fetchall()
    pool_by_topic = {str(r["topic"]): int(r["candidates"]) for r in pool}

    events = conn.execute(
        f"""
        SELECT COUNT(*) AS items, COUNT(DISTINCT {_ENTITY_KEY_SQL}) AS groups
        FROM intel_entries WHERE extracted_at_ms BETWEEN ? AND ? AND importance_score >= 8
        """,
        (ws, we),
    ).fetchone()

    used = len(cited)
    raw_total = sum(raw_window.values())
    return {
        "run": {
            "uk_date": key,
            "status": str(run["status"]),
            "stories": len(stories),
            "cited_entries": used,
            "web_sources": web_sources,
            "window_start_ms": ws,
            "window_end_ms": we,
            "window_hours": round((we - ws) / 3_600_000, 1),
        },
        "funnel_window": {
            "raw_total": raw_total,
            "raw_by_status": raw_window,
            "entries": entries_window,
            "entries_ge_min_score": sum(c for s, c in hist_window.items() if s >= min_score),
            "entries_high": high_window,
            "used": used,
            "rates": {
                "raw_to_used_pct": round(used * 100 / raw_total, 2) if raw_total else 0.0,
                "entries_to_used_pct": round(used * 100 / entries_window, 2) if entries_window else 0.0,
                "high_to_used_pct": round(used * 100 / high_window, 2) if high_window else 0.0,
            },
        },
        "funnel_24h": {
            "raw_total": sum(raw_24h.values()),
            "raw_by_status": raw_24h,
            "entries": sum(hist_24h.values()),
            "entries_high": sum(c for s, c in hist_24h.items() if s >= 8),
        },
        "scores": {
            "triage_window": triage_window,
            "triage_24h": triage_24h,
            "triage_by_prompt_version": triage_by_version,
            "extraction_window": hist_window,
            "extraction_24h": hist_24h,
            "extraction_by_prompt_version": extraction_by_version,
        },
        "enrichment": enrichment,
        "tiers": tiers,
        "candidate_pool": {
            "min_score": int(min_score),
            "per_topic_cap": int(pool_per_topic),
            "available_by_topic": pool_by_topic,
            "visible": sum(min(pool_per_topic, n) for n in pool_by_topic.values()),
        },
        "event_estimate": {
            "high_items": int(events["items"]),
            "distinct_groups": int(events["groups"]),
            "duplicate_pct": round((1 - int(events["groups"]) / int(events["items"])) * 100, 1)
            if int(events["items"])
            else 0.0,
        },
        "sources": _source_rows(conn, key, ws, we, cited),
    }


def _fmt_versions(by_version: dict[str, dict[int, int]]) -> str:
    if not by_version:
        return "无"
    return " · ".join(
        f"{ver} {sum(hist.values())}" for ver, hist in sorted(by_version.items())
    )


def _render_markdown(report: dict[str, Any]) -> str:
    run, window, day = report["run"], report["funnel_window"], report["funnel_24h"]
    rates, pool, events = window["rates"], report["candidate_pool"], report["event_estimate"]
    tiers = report.get("tiers") or {"deep": run["stories"], "brief": 0, "sources_in_brief": 0}
    out = [
        f"# Digest conversion — {run['uk_date']}",
        "",
        f"- 状态 `{run['status']}` · 故事 {run['stories']} · 引用条目 {run['cited_entries']} · 外挂来源 {run['web_sources']}",
        f"- 取数窗口 {_iso_utc(run['window_start_ms'])} → {_iso_utc(run['window_end_ms'])} UTC（{run['window_hours']}h）",
        f"- 分层 deep {tiers.get('deep', 0)} · brief {tiers.get('brief', 0)} · 简讯引用源 {tiers.get('sources_in_brief', 0)}",
        "",
        "## 漏斗",
        "",
        "| 阶段 | 窗口内 | 过去 24h |",
        "|---|---|---|",
        f"| 拉取（去重后 raw） | {window['raw_total']} | {day['raw_total']} |",
        f"| triage 淘汰 | {window['raw_by_status'].get('REJECTED', 0)} | {day['raw_by_status'].get('REJECTED', 0)} |",
        f"| 抽成条目 | {window['entries']} | {day['entries']} |",
        f"| 高分条目（≥8） | {window['entries_high']} | {day['entries_high']} |",
        f"| {'早报' if str(run['uk_date']).endswith('-am') else '晚报'}实际使用 | {window['used']} | — |",
        "",
        f"**转化率**：对拉取 {rates['raw_to_used_pct']}% · 对条目 {rates['entries_to_used_pct']}% · 对高分池 {rates['high_to_used_pct']}%",
        "",
        "## 评分分布",
        "",
    ]
    scores = report["scores"]
    levels = sorted(
        {
            *scores["triage_window"],
            *scores["triage_24h"],
            *scores["extraction_window"],
            *scores["extraction_24h"],
        }
    )
    if levels:
        out += [
            "| 分数 | triage 窗口 | triage 24h | 抽取 窗口 | 抽取 24h |",
            "|---|---|---|---|---|",
        ]
        for level in levels:
            out.append(
                f"| {level} | {scores['triage_window'].get(level, 0)} | "
                f"{scores['triage_24h'].get(level, 0)} | "
                f"{scores['extraction_window'].get(level, 0)} | "
                f"{scores['extraction_24h'].get(level, 0)} |"
            )
    else:
        out.append("无评分数据。")
    out += [
        "",
        f"- triage 按 prompt 版本（近 24h）：{_fmt_versions(scores['triage_by_prompt_version'])}",
        f"- 抽取按 prompt 版本（近 24h）：{_fmt_versions(scores['extraction_by_prompt_version'])}",
        "",
        "## 增强分桶（本轮）",
        "",
    ]
    enrichment = report["enrichment"]
    if enrichment["stories_with_telemetry"]:
        out += [
            f"- 故事 {enrichment['stories_total']} · 有遥测 {enrichment['stories_with_telemetry']}"
            f" · 有社区讨论 {enrichment['stories_with_community']}",
            f"- facts 命中 {enrichment['facts_hits']} · 社区 Tavily {enrichment['community_tavily_hits']}"
            f" · HN 评论 {enrichment['community_hn_hits']} · 专家 {enrichment['expert_hits']}"
            f" · 社区回退 {enrichment['community_fallback_used']}",
        ]
    else:
        out.append(f"故事 {enrichment['stories_total']}，本轮无增强遥测（旧 schema 或未启用）。")
    out += [
        "",
        "## 候选池",
        "",
        f"阈值 ≥{pool['min_score']}，每主题上限 {pool['per_topic_cap']}（可见 {pool['visible']} 条）",
        "",
        "| 主题 | 可用 | 可见 |",
        "|---|---|---|",
    ]
    for topic, available in sorted(pool["available_by_topic"].items(), key=lambda kv: -kv[1]):
        out.append(f"| {topic} | {available} | {min(pool['per_topic_cap'], available)} |")
    out += [
        "",
        "## 重复度（事件估算）",
        "",
        f"高分条目 {events['high_items']} → 估计 {events['distinct_groups']} 个事件，重复约 {events['duplicate_pct']}%",
        "",
        "## 来源",
        "",
        "| 源 | 拉取 | 淘汰 | 抽成 | 高分 | 使用 |",
        "|---|---|---|---|---|---|",
    ]
    for row in report["sources"][:20]:
        out.append(
            f"| `{row['source_id']}` | {row['pulled']} | {row['rejected']} | "
            f"{row['extracted']} | {row['high']} | {row['used']} |"
        )
    idle = [r for r in report["sources"] if r["used"] == 0 and r["high"] == 0]
    out += ["", f"零产出源（0 高分 / 0 使用）：{len(idle)} / {len(report['sources'])}", ""]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only digest conversion report")
    parser.add_argument("--db", default=os.environ.get("INTEL_DB_PATH") or DEFAULT_DB)
    parser.add_argument("--date", default=None, help="run key, e.g. 2026-12-07-pm (default: latest)")
    parser.add_argument("--min-score", type=int, default=6)
    parser.add_argument("--pool-per-topic", type=int, default=40)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of markdown")
    args = parser.parse_args(argv)

    conn = open_read_only(Path(args.db))
    try:
        report = build_report(
            conn,
            run_key=args.date,
            min_score=args.min_score,
            pool_per_topic=args.pool_per_topic,
        )
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else _render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
