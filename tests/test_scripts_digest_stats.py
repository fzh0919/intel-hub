"""L1 schema-driven checks for scripts/digest_stats.py (read-only ops report)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.digest_stats import build_report, open_read_only, _render_markdown
from src.storage.db.schema import apply_schema

NOW = int(datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)

ENRICHMENT = {
    "facts_hits": 3,
    "community_tavily_hits": 2,
    "community_hn_hits": 1,
    "expert_hits": 1,
    "community_fallback_used": 1,
}


def sqlite3_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _drop_column(conn: sqlite3.Connection, table: str, column: str) -> None:
    if column in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def _seed(conn: sqlite3.Connection, *, modern: bool = True) -> None:
    """Seed one run; ``modern=False`` strips v0.2.3 columns to mimic a legacy DB."""
    apply_schema(conn)
    if modern:
        _ensure_column(conn, "raw_items", "triage_prompt_version", "TEXT")
        _ensure_column(conn, "digest_stories", "enrichment_stats_json", "TEXT")
    else:
        _drop_column(conn, "raw_items", "triage_prompt_version")
        _drop_column(conn, "digest_stories", "enrichment_stats_json")

    window_start, window_end = NOW - 6 * 3600_000, NOW
    conn.execute(
        """
        INSERT INTO digest_runs (uk_date, window_start_ms, window_end_ms, item_count,
            digest_markdown, archive_path, status, created_at_ms)
        VALUES ('2026-12-07-pm', ?, ?, 2, '# md', '/tmp/x.md', 'SENT', ?)
        """,
        (window_start, window_end, NOW),
    )
    stats_column = ", enrichment_stats_json" if modern else ""
    for code, ids in (("E1", [1, 2]), ("E2", [2])):
        conn.execute(
            f"""
            INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                headline, entry_ids_json, web_sources_json, created_at_ms{stats_column})
            VALUES ('2026-12-07-pm', '2026-12-07', 'evening', ?, 'finance', 'h', ?, ?, ?{', ?' if modern else ''})
            """,
            (
                code,
                sqlite3_json(ids),
                sqlite3_json([{"url": "https://x"}] * (1 if code == "E1" else 0)),
                NOW,
                *((sqlite3_json(ENRICHMENT),) if modern and code == "E1" else (None,) if modern else ()),
            ),
        )
    raw_ids = []
    rows = (
        ("rss_a", "EXTRACTED", 8, "v3"),
        ("rss_a", "EXTRACTED", 7, "v3"),
        ("rss_b", "EXTRACTED", 7, "v2"),
        ("rss_b", "REJECTED", 4, "v2"),
        ("rss_b", "REJECTED", None, None),
    )
    for idx, (source_id, status, score, version) in enumerate(rows):
        if modern:
            cur = conn.execute(
                """
                INSERT INTO raw_items (source_type, source_id, title, published_at_ms,
                    ingested_at_ms, char_count, status, triage_score, triage_prompt_version)
                VALUES ('rss', ?, 't', ?, ?, 100, ?, ?, ?)
                """,
                (source_id, NOW, window_start + 1000 + idx, status, score, version),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO raw_items (source_type, source_id, title, published_at_ms,
                    ingested_at_ms, char_count, status, triage_score)
                VALUES ('rss', ?, 't', ?, ?, 100, ?, ?)
                """,
                (source_id, NOW, window_start + 1000 + idx, status, score),
            )
        raw_ids.append(int(cur.lastrowid))
    entries = ((raw_ids[0], "finance", 9, "NVDA NVIDIA", "2026-12-07-pm", "v3"),
               (raw_ids[1], "finance", 8, "NVDA NVIDIA", "2026-12-07-pm", "v3"),
               (raw_ids[2], "politics", 6, "TRUMP", None, "v2"))
    for raw_id, topic, score, entities, digest_id, version in entries:
        conn.execute(
            """
            INSERT INTO intel_entries (raw_item_id, topic, importance_score, stance, title_zh,
                summary_zh, entities_text, model_name, prompt_version, digest_id,
                published_at_ms, extracted_at_ms)
            VALUES (?, ?, ?, 'neutral', 'title', 'summary', ?, 'm', ?, ?, ?, ?)
            """,
            (raw_id, topic, score, entities, version, digest_id, NOW, window_start + 5000),
        )
    conn.commit()


class DigestStatsReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "intel_hub.db"
        seed_conn = sqlite3.connect(self.db_path)
        try:
            _seed(seed_conn)
        finally:
            seed_conn.close()
        self.conn = open_read_only(self.db_path)
        self.addCleanup(self._tmp.cleanup)  # LIFO: runs after the connection is closed
        self.addCleanup(self.conn.close)

    def test_run_and_funnel(self) -> None:
        report = build_report(self.conn, now_ms=NOW)
        self.assertEqual(report["run"]["uk_date"], "2026-12-07-pm")
        self.assertEqual(report["run"]["stories"], 2)
        self.assertEqual(report["run"]["cited_entries"], 2)
        self.assertEqual(report["run"]["web_sources"], 1)
        funnel = report["funnel_window"]
        self.assertEqual(funnel["raw_total"], 5)
        self.assertEqual(funnel["raw_by_status"]["REJECTED"], 2)
        self.assertEqual(funnel["entries"], 3)
        self.assertEqual(funnel["entries_high"], 2)
        self.assertEqual(funnel["used"], 2)
        self.assertEqual(funnel["rates"]["high_to_used_pct"], 100.0)
        rendered = _render_markdown(report)
        self.assertIn("转化率", rendered)
        self.assertIn("2026-12-07-pm", rendered)

    def test_candidate_pool_and_events(self) -> None:
        report = build_report(self.conn, now_ms=NOW, min_score=6, pool_per_topic=1)
        self.assertEqual(report["candidate_pool"]["available_by_topic"], {"finance": 2, "politics": 1})
        self.assertEqual(report["candidate_pool"]["visible"], 2)
        self.assertEqual(report["event_estimate"]["high_items"], 2)
        self.assertEqual(report["event_estimate"]["distinct_groups"], 1)
        self.assertEqual(report["event_estimate"]["duplicate_pct"], 50.0)

    def test_source_breakdown(self) -> None:
        sources = {row["source_id"]: row for row in build_report(self.conn, now_ms=NOW)["sources"]}
        self.assertEqual(sources["rss_a"]["pulled"], 2)
        self.assertEqual(sources["rss_a"]["used"], 2)
        self.assertEqual(sources["rss_b"]["rejected"], 2)
        self.assertEqual(sources["rss_b"]["used"], 0)

    def test_morning_run_counts_cited_sources_without_digest_id(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        am_path = Path(tmp.name) / "am.db"
        seed = sqlite3.connect(am_path)
        try:
            _seed(seed)
            ws, we = NOW - 6 * 3600_000, NOW
            seed.execute(
                """
                INSERT INTO digest_runs (uk_date, window_start_ms, window_end_ms, item_count,
                    digest_markdown, archive_path, status, created_at_ms)
                VALUES ('2026-12-07-am', ?, ?, 1, '# am', '/tmp/am.md', 'SENT', ?)
                """,
                (ws, we, NOW + 1000),
            )
            # Morning brief cites entry 3 (rss_b), whose intel_entries.digest_id remains NULL.
            seed.execute(
                """
                INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                    headline, entry_ids_json, web_sources_json, created_at_ms)
                VALUES ('2026-12-07-am', '2026-12-07', 'morning', 'M1', 'politics', 'h', '[3]', '[]', ?)
                """,
                (NOW + 1000,),
            )
            seed.commit()
        finally:
            seed.close()
        conn = open_read_only(am_path)
        self.addCleanup(conn.close)
        report = build_report(conn, run_key="2026-12-07-am", now_ms=NOW)
        sources = {row["source_id"]: row for row in report["sources"]}
        self.assertEqual(sources["rss_b"]["used"], 1)
        self.assertEqual(sources["rss_a"]["used"], 0)
        self.assertIn("早报实际使用", _render_markdown(report))

    def test_24h_window_is_separate(self) -> None:
        report = build_report(self.conn, now_ms=NOW + 48 * 3600_000)
        self.assertEqual(report["funnel_24h"]["raw_total"], 0)
        self.assertEqual(report["funnel_window"]["raw_total"], 5)

    def test_score_histograms_json_and_markdown(self) -> None:
        scores = build_report(self.conn, now_ms=NOW)["scores"]
        self.assertEqual(scores["triage_window"], {4: 1, 7: 2, 8: 1})
        self.assertEqual(scores["triage_24h"], {4: 1, 7: 2, 8: 1})
        self.assertEqual(scores["triage_by_prompt_version"], {"v2": {4: 1, 7: 1}, "v3": {7: 1, 8: 1}})
        self.assertEqual(scores["extraction_window"], {6: 1, 8: 1, 9: 1})
        self.assertEqual(scores["extraction_24h"], {6: 1, 8: 1, 9: 1})
        self.assertEqual(
            scores["extraction_by_prompt_version"], {"v2": {6: 1}, "v3": {8: 1, 9: 1}}
        )
        rendered = _render_markdown(build_report(self.conn, now_ms=NOW))
        self.assertIn("## 评分分布", rendered)
        self.assertIn("| 9 |", rendered)
        self.assertIn("triage 按 prompt 版本（近 24h）：v2 2 · v3 2", rendered)
        self.assertIn("抽取按 prompt 版本（近 24h）：v2 1 · v3 2", rendered)

    def test_enrichment_breakdown(self) -> None:
        enrichment = build_report(self.conn, now_ms=NOW)["enrichment"]
        self.assertEqual(enrichment["stories_total"], 2)
        self.assertEqual(enrichment["stories_with_telemetry"], 1)
        self.assertEqual(enrichment["stories_with_community"], 1)
        self.assertEqual(enrichment["facts_hits"], 3)
        self.assertEqual(enrichment["community_tavily_hits"], 2)
        self.assertEqual(enrichment["community_hn_hits"], 1)
        self.assertEqual(enrichment["expert_hits"], 1)
        self.assertEqual(enrichment["community_fallback_used"], 1)
        rendered = _render_markdown(build_report(self.conn, now_ms=NOW))
        self.assertIn("## 增强分桶（本轮）", rendered)
        self.assertIn("有社区讨论 1", rendered)

    def test_missing_db_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            open_read_only(Path(self._tmp.name) / "absent.db")


class LegacySchemaTest(unittest.TestCase):
    def _open(self, *, drop_triage_score: bool = False) -> sqlite3.Connection:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        path = Path(self._tmp.name) / "legacy.db"
        seed_conn = sqlite3.connect(path)
        try:
            _seed(seed_conn, modern=False)
            if drop_triage_score:
                _drop_column(seed_conn, "raw_items", "triage_score")
                seed_conn.commit()
        finally:
            seed_conn.close()
        conn = open_read_only(path)
        self.addCleanup(conn.close)
        return conn

    def test_legacy_schema_degrades_gracefully(self) -> None:
        report = build_report(self._open(), now_ms=NOW)
        self.assertEqual(
            report["scores"]["triage_by_prompt_version"], {"legacy": {4: 1, 7: 2, 8: 1}}
        )
        self.assertEqual(report["scores"]["extraction_by_prompt_version"]["v2"], {6: 1})
        self.assertEqual(report["enrichment"]["stories_total"], 2)
        self.assertEqual(report["enrichment"]["stories_with_telemetry"], 0)
        self.assertEqual(report["enrichment"]["stories_with_community"], 0)
        self.assertEqual(report["enrichment"]["facts_hits"], 0)
        rendered = _render_markdown(report)
        self.assertIn("## 评分分布", rendered)
        self.assertIn("本轮无增强遥测", rendered)

    def test_missing_triage_score_column_returns_empty(self) -> None:
        report = build_report(self._open(drop_triage_score=True), now_ms=NOW)
        self.assertEqual(report["scores"]["triage_window"], {})
        self.assertEqual(report["scores"]["triage_24h"], {})
        self.assertEqual(report["scores"]["triage_by_prompt_version"], {})
        self.assertEqual(report["scores"]["extraction_window"], {6: 1, 8: 1, 9: 1})
        rendered = _render_markdown(report)
        self.assertIn("triage 按 prompt 版本（近 24h）：无", rendered)
        self.assertIn("| 9 | 0 | 0 | 1 | 1 |", rendered)


if __name__ == "__main__":
    unittest.main()
