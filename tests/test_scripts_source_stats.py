"""Offline tests for scripts/source_stats.py on a synthetic read-only SQLite DB."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.source_stats import analyze, load_source_meta, main
from src.storage.db.schema import apply_schema

NOW = int(datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
DAY_MS = 86_400_000


def _j(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _seed(conn: sqlite3.Connection) -> None:
    apply_schema(conn)
    now = NOW
    raw_ids: dict[str, int] = {}

    def raw(
        source_id: str,
        key: str,
        url: str,
        *,
        status: str = "EXTRACTED",
        ingested_ms: int | None = None,
        topic_hint: str = "tech_ai",
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO raw_items (source_type, source_id, url, topic_hint, title,
                published_at_ms, ingested_at_ms, char_count, status)
            VALUES ('rss', ?, ?, ?, 'synthetic title', ?, ?, 100, ?)
            """,
            (
                source_id,
                url,
                topic_hint,
                ingested_ms if ingested_ms is not None else now - DAY_MS,
                ingested_ms if ingested_ms is not None else now - DAY_MS,
                status,
            ),
        )
        raw_ids[key] = int(cur.lastrowid)
        return raw_ids[key]

    def entry(
        raw_key: str,
        *,
        topic: str,
        score: int,
        published_ms: int | None = None,
    ) -> int:
        ts = published_ms if published_ms is not None else now - DAY_MS
        cur = conn.execute(
            """
            INSERT INTO intel_entries (raw_item_id, topic, importance_score, stance,
                title_zh, summary_zh, model_name, prompt_version, published_at_ms,
                extracted_at_ms)
            VALUES (?, ?, ?, 'neutral', 'title', 'summary', 'm', 'v3', ?, ?)
            """,
            (raw_ids[raw_key], topic, score, ts, ts),
        )
        return int(cur.lastrowid)

    def story(
        run_key: str,
        uk_date: str,
        edition: str,
        code: str,
        topic: str,
        entry_ids: list[int],
        *,
        tier: str = "deep",
        web_sources: list[dict[str, str]] | None = None,
        stats: dict[str, object] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                headline, entry_ids_json, web_sources_json, enrichment_stats_json,
                tier, created_at_ms)
            VALUES (?, ?, ?, ?, ?, 'headline', ?, ?, ?, ?, ?)
            """,
            (
                run_key,
                uk_date,
                edition,
                code,
                topic,
                _j(entry_ids),
                _j(web_sources or []),
                _j(stats or {}),
                tier,
                now - 3600_000,
            ),
        )

    # src_alpha: 4 raw in window (1 rejected, 3 extracted) + 1 raw outside the window.
    raw("src_alpha", "a1", "https://www.alpha.example/a1")
    raw("src_alpha", "a2", "https://alpha.example/a2")
    raw("src_alpha", "a3", "https://other.example/a3")
    raw("src_alpha", "a_rej", "https://alpha.example/rej", status="REJECTED")
    raw(
        "src_alpha",
        "a_old",
        "https://alpha.example/old",
        ingested_ms=now - 15 * DAY_MS,
    )
    e1 = entry("a1", topic="tech_ai", score=9)
    e2 = entry("a2", topic="tech_ai", score=7)
    e3 = entry("a3", topic="tech_ai", score=6)
    assert e3  # extracted but never cited

    # src_beta: 2 raw / 2 entries.
    raw("src_beta", "b1", "https://beta.example/b1", topic_hint="finance")
    raw("src_beta", "b2", "https://beta.example/b2", topic_hint="finance")
    e4 = entry("b1", topic="finance", score=8)
    e5 = entry("b2", topic="finance", score=6)

    # src_gamma: 1 raw / 1 entry.
    raw("src_gamma", "g1", "https://gamma.example/g1", topic_hint="headlines")
    e6 = entry("g1", topic="headlines", score=8)

    # Morning story cites e1.
    story(
        "2026-12-20-am",
        "2026-12-20",
        "morning",
        "M1",
        "tech_ai",
        [e1],
        web_sources=[{"label": "来源", "url": "https://www.alpha.example/a1"}],
    )
    # pm_deep B: 1 local source (alpha), 2 facts links (1 same domain) + reddit.
    story(
        "2026-12-20-pm",
        "2026-12-20",
        "evening",
        "E1",
        "tech_ai",
        [e1, e2],
        web_sources=[
            {"label": "核实1", "url": "https://alpha.example/dup"},
            {"label": "核实2", "url": "https://www.external.example/fact"},
            {"label": "讨论1", "url": "https://reddit.com/r/x"},
        ],
        stats={
            "facts_hits": 2,
            "community_tavily_hits": 1,
            "community_hn_hits": 1,
            "expert_hits": 1,
            "community_fallback_used": 0,
        },
    )
    # pm_deep C: 2 local sources (beta + alpha), 2 facts links (1 same domain) + reddit.
    story(
        "2026-12-20-pm",
        "2026-12-20",
        "evening",
        "E2",
        "finance",
        [e5, e1],
        web_sources=[
            {"label": "核实1", "url": "https://beta.example/same"},
            {"label": "核实2", "url": "https://news.example/other"},
            {"label": "讨论1", "url": "https://www.reddit.com/r/y"},
        ],
        stats={
            "facts_hits": 1,
            "community_tavily_hits": 0,
            "community_hn_hits": 0,
            "expert_hits": 0,
            "community_fallback_used": 0,
        },
    )
    # pm_deep E: 3 local sources (alpha + beta + gamma), no telemetry, 1 non-match fact.
    story(
        "2026-12-20-pm",
        "2026-12-20",
        "evening",
        "E3",
        "headlines",
        [e1, e4, e6],
        web_sources=[{"label": "核实1", "url": "https://inside.example/e"}],
        stats={},
    )
    # pm_brief D: 1 local source (beta).
    story(
        "2026-12-20-pm",
        "2026-12-20",
        "evening",
        "E4",
        "finance",
        [e4],
        tier="brief",
        web_sources=[{"label": "原文1", "url": "https://beta.example/b1"}],
        stats={"brief_fallback": False},
    )
    conn.execute(
        "INSERT INTO source_health (source_id, source_type, consecutive_failures) "
        "VALUES ('src_alpha', 'rss', 2)"
    )
    conn.commit()


def _config(path: Path) -> Path:
    path.write_text(
        "sources:\n"
        "  - source_id: src_alpha\n"
        "    source_type: rss\n"
        "    topic_hint: tech_ai\n"
        "    url: https://example.com/alpha\n"
        "    digest_eligible: true\n"
        "  - source_id: src_beta\n"
        "    source_type: rss\n"
        "    topic_hint: finance\n"
        "    url: https://example.com/beta\n"
        "    digest_eligible: false\n"
        "  - source_id: src_gamma\n"
        "    source_type: rss\n"
        "    topic_hint: headlines\n"
        "    url: https://example.com/gamma\n"
        "    digest_eligible: true\n",
        encoding="utf-8",
    )
    return path


class SourceStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "synthetic.db"
        self.config = _config(self.tmp / "config.yaml")
        conn = sqlite3.connect(self.db)
        try:
            _seed(conn)
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _report(self) -> dict:
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return analyze(
                conn,
                source_meta=load_source_meta(self.config),
                days=14,
                now_ms=NOW,
                db_label=str(self.db),
            )
        finally:
            conn.close()

    def test_source_funnel_and_adoption(self) -> None:
        report = self._report()
        by_id = {row["source_id"]: row for row in report["sources"]}
        alpha = by_id["src_alpha"]
        self.assertEqual(alpha["topic"], "tech_ai")
        self.assertEqual(alpha["elig"], "Y")
        self.assertEqual(alpha["pull"], 4)
        self.assertEqual(alpha["rejected"], 1)
        self.assertEqual(alpha["rej_pct"], 25.0)
        self.assertEqual(alpha["ext"], 3)
        self.assertEqual(alpha["hi8"], 1)
        self.assertEqual((alpha["am"], alpha["pm_deep"], alpha["pm_brief"]), (1, 2, 0))
        self.assertEqual(alpha["tot_used"], 2)
        self.assertEqual(alpha["adoption_pct"], 50.0)
        self.assertEqual(alpha["fail"], 2)

        beta = by_id["src_beta"]
        self.assertEqual(beta["elig"], "N")
        self.assertEqual(beta["pull"], 2)
        self.assertEqual((beta["am"], beta["pm_deep"], beta["pm_brief"]), (0, 2, 1))
        self.assertEqual(beta["tot_used"], 2)
        self.assertEqual(beta["adoption_pct"], 100.0)
        self.assertEqual(beta["fail"], 0)

        gamma = by_id["src_gamma"]
        self.assertEqual(gamma["topic"], "headlines")
        self.assertEqual(gamma["pull"], 1)
        self.assertEqual(gamma["tot_used"], 1)

    def test_aggregation_distribution(self) -> None:
        aggregation = self._report()["aggregation"]
        am = aggregation["am"]
        self.assertEqual(am["stories"], 1)
        self.assertEqual((am["one"], am["two"], am["three_plus"]), (1, 0, 0))
        self.assertEqual(am["one_pct"], 100.0)
        self.assertEqual(am["avg_sources"], 1.0)
        self.assertEqual(am["avg_links"], 1.0)

        pm_deep = aggregation["pm_deep"]
        self.assertEqual(pm_deep["stories"], 3)
        self.assertEqual((pm_deep["one"], pm_deep["two"], pm_deep["three_plus"]), (1, 1, 1))
        self.assertEqual(pm_deep["one_pct"], 33.3)
        self.assertEqual(pm_deep["two_pct"], 33.3)
        self.assertEqual(pm_deep["three_plus_pct"], 33.3)
        self.assertEqual(pm_deep["avg_sources"], 2.0)
        self.assertEqual(pm_deep["avg_links"], round(7 / 3, 2))

        pm_brief = aggregation["pm_brief"]
        self.assertEqual(pm_brief["stories"], 1)
        self.assertEqual(pm_brief["one_pct"], 100.0)

    def test_pm_deep_enrichment_by_topic_and_links(self) -> None:
        report = self._report()
        enrichment = report["pm_deep_enrichment"]
        overall = enrichment["overall"]
        self.assertEqual(overall["stories_total"], 3)
        self.assertEqual(overall["stories_with_telemetry"], 2)
        self.assertEqual(overall["facts_hits_total"], 3)
        self.assertEqual(overall["community_hn_stories"], 1)
        self.assertEqual(overall["hn_hit_rate_pct"], 50.0)
        self.assertEqual(overall["expert_hits_total"], 1)

        by_topic = enrichment["by_topic"]
        self.assertEqual(by_topic["tech_ai"]["hn_hit_rate_pct"], 100.0)
        self.assertEqual(by_topic["finance"]["hn_hit_rate_pct"], 0.0)
        self.assertEqual(by_topic["headlines"]["stories_total"], 1)
        self.assertEqual(by_topic["headlines"]["stories_with_telemetry"], 0)
        self.assertEqual(by_topic["headlines"]["hn_hit_rate_pct"], 0.0)

        links = report["pm_deep_links"]
        self.assertEqual(links["total_links"], 7)
        self.assertEqual(links["top_domains"][0], {"domain": "reddit.com", "count": 2})
        self.assertEqual(links["facts_links_total"], 5)
        self.assertEqual(links["facts_links_same_domain"], 2)
        self.assertEqual(links["facts_same_domain_pct"], 40.0)
        self.assertEqual(links["stories_with_facts_links"], 3)
        self.assertEqual(links["stories_with_same_domain_facts"], 2)
        self.assertEqual(links["stories_same_domain_pct"], 66.7)

    def test_main_renders_text_and_handles_missing_db(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(
                ["--db", str(self.db), "--days", "14", "--config", str(self.config)]
            )
        self.assertEqual(code, 0)
        text = out.getvalue()
        for marker in (
            "[1] 分源漏斗",
            "[2] 聚合度分布",
            "[3] pm_deep 增强分桶",
            "facts_web 同本地原文域名",
            "src_alpha",
        ):
            self.assertIn(marker, text)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            missing = main(
                ["--db", str(self.tmp / "missing.db"), "--config", str(self.config)]
            )
        self.assertEqual(missing, 2)
        self.assertIn("database not found", err.getvalue())


if __name__ == "__main__":
    unittest.main()
