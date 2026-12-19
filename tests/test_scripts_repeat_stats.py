"""Offline tests for scripts/repeat_stats.py on a synthetic read-only SQLite DB."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import repeat_stats
from src.storage.db.schema import apply_schema

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "repeat_stats.py"


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000
    )


# Timeline anchors (all synthetic).
CREATED_A = _ts(2026, 11, 10, 20, 0)  # 2026-11-10-pm
CREATED_B = _ts(2026, 11, 11, 7, 0)  # 2026-11-11-am
CREATED_C = _ts(2026, 11, 11, 20, 0)  # 2026-11-11-pm
CREATED_D = _ts(2026, 11, 12, 7, 0)  # 2026-11-12-am


class _Seeder:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def entry(
        self, published_ms: int, entities: tuple[tuple[str, str], ...] = ()
    ) -> int:
        raw_id = self.conn.execute(
            """
            INSERT INTO raw_items (source_type, source_id, title, published_at_ms,
                ingested_at_ms, char_count)
            VALUES ('rss', 'synthetic', 'synthetic title', ?, ?, 10)
            """,
            (published_ms, published_ms),
        ).lastrowid
        entry_id = self.conn.execute(
            """
            INSERT INTO intel_entries (raw_item_id, topic, importance_score, stance,
                title_zh, summary_zh, model_name, prompt_version, published_at_ms,
                extracted_at_ms)
            VALUES (?, 'tech_ai', 7, 'neutral', 'synthetic', 'synthetic', 'm', 'v', ?, ?)
            """,
            (raw_id, published_ms, published_ms),
        ).lastrowid
        for canonical, display in entities:
            self.conn.execute(
                """
                INSERT INTO item_entities (intel_entry_id, entity_type, canonical_id,
                    display_name, sentiment, confidence, importance_score, stance,
                    published_at_ms)
                VALUES (?, 'organization', ?, ?, 'neutral', 0.9, 7, 'neutral', ?)
                """,
                (entry_id, canonical, display, published_ms),
            )
        return int(entry_id)

    def story(
        self,
        run_key: str,
        uk_date: str,
        edition: str,
        code: str,
        topic: str,
        headline: str,
        *,
        entry_ids: list[int],
        created_at_ms: int,
        storyline_key: str = "",
        follow_up_of: str = "",
        major_turn: int = 0,
        tier: str = "deep",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                storyline_key, headline, facts_text, entry_ids_json, tier, follow_up_of,
                major_turn, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?)
            """,
            (
                run_key,
                uk_date,
                edition,
                code,
                topic,
                storyline_key,
                headline,
                json.dumps(entry_ids),
                tier,
                follow_up_of,
                major_turn,
                created_at_ms,
            ),
        )


def _seed_db(path: Path) -> None:
    """Seed synthetic stories covering every in-issue and cross-issue case."""
    conn = sqlite3.connect(path)
    try:
        apply_schema(conn)
        seed = _Seeder(conn)

        # Older issue outside the 7-day window, no adjacent issues: only populates all-time trend.
        z1 = seed.entry(_ts(2026, 11, 1, 17, 0), (("HARBOR", "Harbor Authority"),))
        seed.story(
            "2026-11-01-pm", "2026-11-01", "evening", "E1", "finance",
            "Synthetic harbor tariff plan announced",
            entry_ids=[z1], created_at_ms=_ts(2026, 11, 1, 20, 0),
            storyline_key="old-harbor",
        )

        # 2026-11-10-pm (source issue A).
        a1 = seed.entry(
            _ts(2026, 11, 10, 17, 0),
            (("ACME", "Acme Corp"), ("ORBIT", "Orbital Relay")),
        )
        a2 = seed.entry(_ts(2026, 11, 10, 16, 30), (("NORTHWIND", "Northwind Bank"),))
        a3 = seed.entry(_ts(2026, 11, 10, 15, 0), (("CONTOSO", "Contoso Energy"),))
        a4 = seed.entry(_ts(2026, 11, 10, 14, 0), (("BLUEPEAK", "Bluepeak Telecom"),))
        seed.story(
            "2026-11-10-pm", "2026-11-10", "evening", "E1", "tech_ai",
            "Acme Corp launches orbital relay satellite",
            entry_ids=[a1], created_at_ms=CREATED_A, storyline_key="acme-orbital-relay",
        )
        seed.story(
            "2026-11-10-pm", "2026-11-10", "evening", "E2", "finance",
            "Northwind Bank cuts lending rate",
            entry_ids=[a2], created_at_ms=CREATED_A, storyline_key="northwind-rate-cut",
        )
        seed.story(
            "2026-11-10-pm", "2026-11-10", "evening", "E3", "politics",
            "Contoso Energy wins grid contract",
            entry_ids=[a3], created_at_ms=CREATED_A, storyline_key="contoso-grid",
        )
        seed.story(
            "2026-11-10-pm", "2026-11-10", "evening", "E4", "tech_ai",
            "Bluepeak Telecom raises spectrum fee",
            entry_ids=[a4], created_at_ms=CREATED_A, storyline_key="bluepeak-spectrum",
        )

        # 2026-11-11-am (issue B): cross-topic and same-topic in-issue repeats + pm->am cases.
        b1 = seed.entry(
            _ts(2026, 11, 11, 5, 0),
            (("ACME", "Acme Corp"), ("ORBIT", "Orbital Relay")),
        )
        b2 = seed.entry(_ts(2026, 11, 10, 16, 45), (("NORTHWIND", "Northwind Bank"),))
        b3 = seed.entry(_ts(2026, 11, 11, 4, 0), (("CONTOSO", "Contoso Energy"),))
        b4 = seed.entry(_ts(2026, 11, 11, 3, 0), (("HELIOS", "Helios Labs"),))
        b5 = seed.entry(_ts(2026, 11, 11, 3, 10), (("HELIOS", "Helios Labs"),))
        b6 = seed.entry(_ts(2026, 11, 11, 2, 0), (("VERTEX", "Vertex Rail"),))
        b7 = seed.entry(_ts(2026, 11, 11, 2, 30), (("VERTEX", "Vertex Rail"),))
        b8 = seed.entry(_ts(2026, 11, 11, 1, 0), (("Acme Corp", "Acme Corp"),))
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M1", "tech_ai",
            "Acme Corp launches orbital relay satellite",
            entry_ids=[b1], created_at_ms=CREATED_B,
            storyline_key="acme-orbital-relay", follow_up_of="2026-11-10-pm:E1",
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M2", "finance",
            "Northwind Bank cuts lending rate",
            entry_ids=[b2], created_at_ms=CREATED_B, storyline_key="northwind-rate-cut",
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M3", "politics",
            "Contoso Energy wins grid contract",
            entry_ids=[b3], created_at_ms=CREATED_B, storyline_key="contoso-grid",
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M4", "tech_ai",
            "Helios Labs unveils cargo drone",
            entry_ids=[b4], created_at_ms=CREATED_B,
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M5", "finance",
            "Helios Labs unveils cargo drone",
            entry_ids=[b5], created_at_ms=CREATED_B,
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M6", "finance",
            "Vertex Rail opens harbor freight tunnel",
            entry_ids=[b6], created_at_ms=CREATED_B, storyline_key="vertex-tunnel",
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M7", "finance",
            "Vertex Rail tunnel opens after review",
            entry_ids=[b7], created_at_ms=CREATED_B, storyline_key="vertex-tunnel",
        )
        seed.story(
            "2026-11-11-am", "2026-11-11", "morning", "M8", "tech_ai",
            "Acme Corp recalls kitchen kettle",
            entry_ids=[b8], created_at_ms=CREATED_B,
        )

        # 2026-11-11-pm (issue C): pm->pm stale/new + am->pm allowed follow-up.
        c1 = seed.entry(
            _ts(2026, 11, 11, 19, 0),
            (("ACME", "Acme Corp"), ("ORBIT", "Orbital Relay")),
        )
        c2 = seed.entry(_ts(2026, 11, 10, 14, 30), (("BLUEPEAK", "Bluepeak Telecom"),))
        seed.story(
            "2026-11-11-pm", "2026-11-11", "evening", "E1", "tech_ai",
            "Acme Corp launches orbital relay satellite",
            entry_ids=[c1], created_at_ms=CREATED_C,
            storyline_key="acme-orbital-relay", follow_up_of="2026-11-11-am:M1",
        )
        seed.story(
            "2026-11-11-pm", "2026-11-11", "evening", "E2", "tech_ai",
            "Bluepeak Telecom raises spectrum fee",
            entry_ids=[c2], created_at_ms=CREATED_C, storyline_key="bluepeak-spectrum",
        )

        # 2026-11-12-am (issue D): am->am stale (old entry, same storyline as yesterday's am).
        d1 = seed.entry(_ts(2026, 11, 11, 4, 10), (("CONTOSO", "Contoso Energy"),))
        seed.story(
            "2026-11-12-am", "2026-11-12", "morning", "M1", "politics",
            "Contoso Energy wins grid contract",
            entry_ids=[d1], created_at_ms=CREATED_D, storyline_key="contoso-grid",
        )
        conn.commit()
    finally:
        conn.close()


def _kept_temp_dir() -> tuple[tempfile.TemporaryDirectory[str], Path]:
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "synthetic.db"
    _seed_db(db_path)
    return tmp, db_path


def _pair_by_refs(pairs: list[dict], left: str, right: str) -> dict:
    for pair in pairs:
        refs = {pair.get("source_ref"), pair.get("target_ref"), pair.get("a_ref"), pair.get("b_ref")}
        if left in refs and right in refs:
            return pair
    raise AssertionError(f"pair {left} / {right} not found in {len(pairs)} pairs")


class RepeatStatsDbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.db_path = _kept_temp_dir()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _report(self, days: int | None = None) -> dict:
        return repeat_stats.build_report(self.db_path, days=days)

    def test_load_stories_aggregates_entities_and_entry_timestamps(self) -> None:
        conn = repeat_stats.open_read_only(self.db_path)
        try:
            stories = repeat_stats.load_stories(conn)
        finally:
            conn.close()
        by_ref = {story["ref"]: story for story in stories}
        self.assertEqual(len(stories), 16)
        story = by_ref["2026-11-11-am:M1"]
        self.assertEqual(story["storyline_key"], "acme-orbital-relay")
        self.assertEqual(story["follow_up_of"], "2026-11-10-pm:E1")
        self.assertEqual(len(story["entry_ids"]), 1)
        self.assertEqual(
            story["entities"],
            [
                {"canonical_id": "ACME", "display_name": "Acme Corp"},
                {"canonical_id": "ORBIT", "display_name": "Orbital Relay"},
            ],
        )
        self.assertIn(story["entry_ids"][0], story["entry_published_ms"])

    def test_in_issue_pairs_same_topic_and_cross_topic_only(self) -> None:
        report = self._report()
        section = report["in_issue"]
        self.assertEqual(section["count"], 2)
        refs = {frozenset((p["a_ref"], p["b_ref"])) for p in section["pairs"]}
        self.assertEqual(
            refs,
            {
                frozenset(("2026-11-11-am:M4", "2026-11-11-am:M5")),
                frozenset(("2026-11-11-am:M6", "2026-11-11-am:M7")),
            },
        )
        helios = _pair_by_refs(section["pairs"], "2026-11-11-am:M4", "2026-11-11-am:M5")
        self.assertFalse(helios["same_topic"])
        self.assertEqual({helios["a_topic"], helios["b_topic"]}, {"tech_ai", "finance"})
        vertex = _pair_by_refs(section["pairs"], "2026-11-11-am:M6", "2026-11-11-am:M7")
        self.assertTrue(vertex["same_topic"])
        # Same-company different-event story is not counted as a repeat.
        all_refs = {ref for pair in section["pairs"] for ref in (pair["a_ref"], pair["b_ref"])}
        self.assertNotIn("2026-11-11-am:M8", all_refs)
        self.assertNotIn("2026-11-11-am:M1", all_refs)

    def test_cross_issue_transitions_and_classification(self) -> None:
        report = self._report()
        section = report["cross_issue"]
        counts = section["counts"]
        self.assertEqual(section["total"], 7)
        self.assertEqual(
            {t: counts[t]["matched"] for t in repeat_stats.TRANSITIONS},
            {"pm->am": 3, "am->am": 1, "pm->pm": 2, "am->pm": 1},
        )
        # pm->am: follow-up, stale, new.
        pm_am = _pair_by_refs(
            section["pairs"], "2026-11-10-pm:E1", "2026-11-11-am:M1"
        )
        self.assertEqual((pm_am["transition"], pm_am["kind"]), ("pm->am", "follow_up"))
        pm_am_stale = _pair_by_refs(
            section["pairs"], "2026-11-10-pm:E2", "2026-11-11-am:M2"
        )
        self.assertEqual(pm_am_stale["kind"], "stale")
        pm_am_new = _pair_by_refs(
            section["pairs"], "2026-11-10-pm:E3", "2026-11-11-am:M3"
        )
        self.assertEqual(pm_am_new["kind"], "new")
        # am->am stale: matched storyline, old entry, no follow_up_of.
        am_am = _pair_by_refs(
            section["pairs"], "2026-11-11-am:M3", "2026-11-12-am:M1"
        )
        self.assertEqual((am_am["transition"], am_am["kind"]), ("am->am", "stale"))
        # pm->pm: one new (entry published after source created_at), one stale.
        pm_pm_new = _pair_by_refs(
            section["pairs"], "2026-11-10-pm:E1", "2026-11-11-pm:E1"
        )
        self.assertEqual((pm_pm_new["transition"], pm_pm_new["kind"]), ("pm->pm", "new"))
        pm_pm_stale = _pair_by_refs(
            section["pairs"], "2026-11-10-pm:E4", "2026-11-11-pm:E2"
        )
        self.assertEqual(pm_pm_stale["kind"], "stale")
        # am->pm allowed by design and shown only.
        am_pm = _pair_by_refs(
            section["pairs"], "2026-11-11-am:M1", "2026-11-11-pm:E1"
        )
        self.assertEqual((am_pm["transition"], am_pm["kind"]), ("am->pm", "follow_up"))
        self.assertTrue(am_pm["allowed_by_design"])
        self.assertTrue(counts["am->pm"]["allowed_by_design"])
        self.assertFalse(counts["pm->am"]["allowed_by_design"])
        self.assertEqual(counts["pm->am"], {
            "matched": 3, "follow_up": 1, "stale": 1, "new": 1, "allowed_by_design": False,
        })
        self.assertEqual(counts["pm->pm"]["stale"], 1)
        self.assertEqual(counts["pm->pm"]["new"], 1)
        self.assertEqual(counts["am->am"]["stale"], 1)
        self.assertEqual(section["fault_stale_total"], 3)

    def test_trend_days_window_and_all_issues(self) -> None:
        report = self._report(days=7)
        trend = report["trend"]
        self.assertEqual(trend["anchor_date"], "2026-11-12")
        self.assertEqual(trend["cutoff_date"], "2026-11-06")
        rows = {row["run_key"]: row for row in trend["rows"]}
        self.assertEqual(
            [row["run_key"] for row in trend["rows"]],
            ["2026-11-10-pm", "2026-11-11-am", "2026-11-11-pm", "2026-11-12-am"],
        )
        self.assertEqual(rows["2026-11-10-pm"]["stories"], 4)
        self.assertEqual(rows["2026-11-10-pm"]["in_issue_repeats"], 0)
        self.assertEqual(
            {k: rows["2026-11-11-am"][k] for k in ("stories", "in_issue_repeats", "stale", "follow_up", "new", "allowed_am_pm")},
            {"stories": 8, "in_issue_repeats": 2, "stale": 1, "follow_up": 1, "new": 1, "allowed_am_pm": 0},
        )
        self.assertEqual(
            {k: rows["2026-11-11-pm"][k] for k in ("stories", "in_issue_repeats", "stale", "follow_up", "new", "allowed_am_pm")},
            {"stories": 2, "in_issue_repeats": 0, "stale": 1, "follow_up": 0, "new": 1, "allowed_am_pm": 1},
        )
        self.assertEqual(
            {k: rows["2026-11-12-am"][k] for k in ("stories", "in_issue_repeats", "stale", "follow_up", "new", "allowed_am_pm")},
            {"stories": 1, "in_issue_repeats": 0, "stale": 1, "follow_up": 0, "new": 0, "allowed_am_pm": 0},
        )
        self.assertNotIn("2026-11-01-pm", rows)

        all_trend = repeat_stats.build_report(self.db_path)["trend"]
        self.assertIsNone(all_trend["days"])
        self.assertIsNone(all_trend["cutoff_date"])
        self.assertEqual(len(all_trend["rows"]), 5)
        self.assertEqual(all_trend["rows"][0]["run_key"], "2026-11-01-pm")
        # A one-day window keeps only the newest issue date's issues.
        one_day = repeat_stats.build_report(self.db_path, days=1)["trend"]
        self.assertEqual([row["run_key"] for row in one_day["rows"]], ["2026-11-12-am"])

    def test_json_output_structure_and_counts(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = repeat_stats.main(["--db", str(self.db_path), "--days", "7", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["db"], str(self.db_path))
        self.assertEqual(payload["in_issue"]["count"], 2)
        self.assertEqual(payload["cross_issue"]["total"], 7)
        self.assertEqual(payload["cross_issue"]["fault_stale_total"], 3)
        self.assertEqual(
            list(payload["cross_issue"]["counts"].keys()),
            ["pm->am", "am->am", "pm->pm", "am->pm"],
        )
        self.assertEqual(payload["trend"]["anchor_date"], "2026-11-12")
        self.assertEqual(len(payload["trend"]["rows"]), 4)

    def test_explain_prints_signals_and_evidence(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = repeat_stats.main(["--db", str(self.db_path), "--explain"])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        for token in (
            "[1] In-issue repeat pairs: 2",
            "[2] Cross-issue repeat pairs: total=7 fault_stale=3",
            "headline_ratio=",
            "storyline_key_match=True",
            "shared_entities=",
            "follow_up_of=",
            "source_created_at_ms=",
            "target_entries_published_at_ms=",
            "all_target_entries_before_source=True",
            "am->pm: matched=1 follow_up=1 stale=0 new=0 (allowed by design, shown only)",
            "2026-11-11-am:M4",
            "[3] Trend (all issues)",
        ):
            self.assertIn(token, text)
        # Without --explain the output stays concise (no per-pair signals/evidence).
        concise = io.StringIO()
        with contextlib.redirect_stdout(concise):
            repeat_stats.main(["--db", str(self.db_path)])
        self.assertNotIn("signals:", concise.getvalue())
        self.assertIn("'Helios Labs unveils cargo drone'", concise.getvalue())

    def test_read_only_connection_and_file_unchanged(self) -> None:
        before = self.db_path.read_bytes()
        conn = repeat_stats.open_read_only(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO digest_stories (run_key, uk_date, edition, story_code, "
                    "topic, headline, created_at_ms) VALUES ('x', 'x', 'x', 'E1', 't', 'h', 0)"
                )
        finally:
            conn.close()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = repeat_stats.main(["--db", str(self.db_path), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertFalse((self.db_path.parent / "synthetic.db-wal").exists())

    def test_missing_db_returns_nonzero_with_clear_message(self) -> None:
        missing = self.db_path.parent / "does-not-exist.db"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = repeat_stats.main(["--db", str(missing)])
        self.assertNotEqual(rc, 0)
        self.assertIn("database not found", err.getvalue())
        self.assertFalse(missing.exists())

    def test_classify_helper_edge_cases(self) -> None:
        source = {"ref": "r:E1", "created_at_ms": 1000}
        follow = {
            "ref": "r2:E1", "follow_up_of": "R:E1", "created_at_ms": 2000,
            "entry_ids": [1], "entry_published_ms": {1: 900},
        }
        self.assertEqual(repeat_stats.classify_cross_pair(source, follow), "follow_up")
        no_entries = {"ref": "r2:E2", "follow_up_of": "", "created_at_ms": 2000, "entry_ids": []}
        self.assertEqual(repeat_stats.classify_cross_pair(source, no_entries), "new")
        unknown_entry = {
            "ref": "r2:E3", "follow_up_of": "", "created_at_ms": 2000,
            "entry_ids": [7], "entry_published_ms": {},
        }
        self.assertEqual(repeat_stats.classify_cross_pair(source, unknown_entry), "new")
        boundary = {
            "ref": "r2:E4", "follow_up_of": "", "created_at_ms": 2000,
            "entry_ids": [8], "entry_published_ms": {8: 1000},
        }
        self.assertEqual(repeat_stats.classify_cross_pair(source, boundary), "new")


class RepeatStatsSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "synthetic.db"
        _seed_db(self.db_path)

    def test_subprocess_runs_from_another_cwd(self) -> None:
        other_cwd = Path(self._tmp.name) / "elsewhere"
        other_cwd.mkdir()
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(self.db_path), "--days", "7", "--json"],
            cwd=other_cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["in_issue"]["count"], 2)
        self.assertEqual(payload["cross_issue"]["total"], 7)
        self.assertEqual(len(payload["trend"]["rows"]), 4)

    def test_subprocess_missing_db_fails_clearly(self) -> None:
        missing = Path(self._tmp.name) / "missing.db"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(missing), "--json"],
            cwd=self._tmp.name,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("database not found", proc.stderr)
        self.assertFalse(missing.exists())

    def test_subprocess_defers_to_env_default_db(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--json"],
            cwd=self._tmp.name,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "INTEL_DB_PATH": str(self.db_path)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["stories_total"], 16)


if __name__ == "__main__":
    unittest.main()
