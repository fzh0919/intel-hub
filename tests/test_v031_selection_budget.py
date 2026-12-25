"""w2-T3: evening selection tier prompt + fair global packing budget (L4)."""

from __future__ import annotations

import json
import unittest
from typing import Any

from src.common.schemas import EveningStoryPlanItem
from src.common.topics import ACTIVE_TOPICS
from src.pipeline.briefing_prompts import (
    _pack_entries,
    _pack_entries_fair,
    build_evening_selection_prompts,
    build_story_deep_ask_prompts,
    build_story_dossier_prompts,
)

_TS = 1_796_567_520_000


def _realistic_entry(intel_id: int, topic: str) -> dict[str, Any]:
    """Real-length row: ~280-char summary, three 160-char claims, URL/source overhead."""
    return {
        "id": intel_id,
        "topic": topic,
        "title_zh": f"{topic} 标题 {intel_id} " + "题" * 24,
        "summary_zh": f"摘要{intel_id} " + "摘" * 280,
        "key_claims": [f"claim{intel_id}-{n} " + "c" * 160 for n in range(3)],
        "stance": "INFO",
        "source_type": "rss",
        "source_id": f"rss_{topic}",
        "importance_score": 8,
        "url": f"https://example.com/{topic}/{intel_id}",
        "published_at_ms": _TS,
        "storyline_key": f"{topic}-{intel_id}",
    }


def _four_topics(per_topic: int = 40) -> dict[str, list[dict[str, Any]]]:
    by_topic: dict[str, list[dict[str, Any]]] = {}
    next_id = 1000
    for topic in ACTIVE_TOPICS:
        rows = []
        for _ in range(per_topic):
            next_id += 1
            rows.append(_realistic_entry(next_id, topic))
        by_topic[topic] = rows
    return by_topic


class FairPackingTests(unittest.TestCase):
    def test_fair_budget_gives_every_topic_its_quota_floor_and_keeps_tech_ai(self) -> None:
        by_topic = _four_topics(per_topic=40)
        with self.assertLogs("src.pipeline.briefing_packing", level="INFO") as logs:
            blocks = _pack_entries_fair(
                by_topic, budget=110_000, limit_per_topic=36, summary_chars=280)
        counts = {block["topic"]: len(block["entries"]) for block in blocks}
        for topic in ACTIVE_TOPICS:
            self.assertGreater(counts[topic], 0, f"{topic} packed nothing")
            quota_floor = len(_pack_entries(
                by_topic[topic], limit=36, summary_chars=280, budget=110_000 // 4,
                key_claims_limit=3, claim_chars=160))
            self.assertGreaterEqual(
                counts[topic], quota_floor,
                f"{topic} packed {counts[topic]} < quota floor {quota_floor}")
        self.assertGreater(counts["tech_ai"], 0)
        total = sum(len(json.dumps(e, ensure_ascii=False)) for b in blocks for e in b["entries"])
        self.assertLessEqual(total, 110_000)
        # Selection packing uses the trimmed claims shape (3 claims x <=160 chars).
        packed = blocks[0]["entries"][0]
        self.assertLessEqual(len(packed["key_claims"]), 3)
        self.assertTrue(all(len(c) <= 160 for c in packed["key_claims"]))
        self.assertTrue(any("tech_ai" in line for line in logs.output))

    def test_pass2_redistributes_unfilled_quota_to_tech_ai(self) -> None:
        by_topic = _four_topics(per_topic=40)
        for row in by_topic["headlines"]:  # short rows: headlines exhausts 36 under quota
            row["summary_zh"] = "短摘要"
            row["key_claims"] = ["短claim"]
        blocks = _pack_entries_fair(
            by_topic, budget=110_000, limit_per_topic=36, summary_chars=280)
        counts = {block["topic"]: len(block["entries"]) for block in blocks}
        self.assertEqual(counts["headlines"], 36)
        quota_floor_tech = len(_pack_entries(
            by_topic["tech_ai"], limit=36, summary_chars=280, budget=110_000 // 4,
            key_claims_limit=3, claim_chars=160))
        # Only pass-2 redistribution of headlines' unused quota explains exceeding the floor.
        self.assertGreater(counts["tech_ai"], quota_floor_tech)
        total = sum(len(json.dumps(e, ensure_ascii=False)) for b in blocks for e in b["entries"])
        self.assertLessEqual(total, 110_000)

    def test_selection_prompt_packs_up_to_36_per_topic_at_280_chars(self) -> None:
        rows = [_realistic_entry(9000 + i * 100, "tech_ai") for i in range(40)]
        rows[35]["summary_zh"] = "M36-" + "a" * 276 + "TAIL36"  # 280-char head kept, tail cut
        rows[36]["storyline_key"] = "MARKER-37TH"
        _system, user = build_evening_selection_prompts(
            uk_date="2026-12-09", by_topic={"tech_ai": rows}, morning_stories=[])
        self.assertIn(rows[35]["storyline_key"], user)   # 36th row (index 35) is packed
        self.assertIn("M36-", user)
        self.assertNotIn("TAIL36", user)                 # summary_chars=280 at the call site
        self.assertNotIn("MARKER-37TH", user)            # 37th row beyond limit_per_topic=36


class DefaultPackingUnchangedTests(unittest.TestCase):
    def _row_with_long_claims(self) -> dict[str, Any]:
        claims = [f"claim-{n}-" + "x" * 220 + f"TAIL{n}" for n in range(6)]
        return {
            "id": 7, "topic": "tech_ai", "title_zh": "样本标题",
            "summary_zh": "样本摘要", "key_claims": claims, "stance": "INFO",
            "importance_score": 9, "source_id": "rss_test", "source_type": "rss",
            "url": "https://example.com/7", "published_at_ms": _TS,
            "raw_text": "raw body 7",
        }

    def test_pack_entries_defaults_match_explicit_5x220(self) -> None:
        row = self._row_with_long_claims()
        default = _pack_entries([row], limit=1, summary_chars=600, body_chars=5000, budget=60_000)
        explicit = _pack_entries(
            [row], limit=1, summary_chars=600, body_chars=5000, budget=60_000,
            key_claims_limit=5, claim_chars=220)
        self.assertEqual(default, explicit)
        self.assertEqual(len(default[0]["key_claims"]), 5)
        self.assertTrue(all(len(c) == 220 for c in default[0]["key_claims"]))

    def test_dossier_and_ask_keep_default_claims_shape(self) -> None:
        row = self._row_with_long_claims()
        _sys, dossier_user = build_story_dossier_prompts(
            uk_date="2026-12-09",
            plan_item=EveningStoryPlanItem(
                topic="tech_ai", headline_hint="x", entry_ids=[7],
                fact_query="f", community_query="c", expert_query="e"),
            local_entries=[row], enriched={})
        _sys2, ask_user = build_story_deep_ask_prompts(
            story={"story_code": "E3", "topic": "tech_ai", "headline": "h",
                   "facts_text": "facts", "entry_ids": [7]},
            linked_entries=[row], question="why?")
        for user in (dossier_user, ask_user):
            self.assertIn("claim-4-", user)          # 5th claim (index 4) still present
            self.assertNotIn("TAIL5", user)          # 6th claim dropped by [:5]
            self.assertNotIn("TAIL0", user)          # 220-char truncation kept


class SelectionPromptTierTests(unittest.TestCase):
    def _prompts(self) -> tuple[str, str]:
        yesterday = [
            {"ref": f"2026-12-08-pm:E{i + 1}", "storyline_key": f"old-{i}", "topic": "finance",
             "headline": f"昨日标题 {i}", "facts_text": "F" * 200,
             "entities": ["Alpha Corp", "Beta Bank"],
             "brief": f"BRIEFONLY{i}"}
            for i in range(30)
        ]
        return build_evening_selection_prompts(
            uk_date="2026-12-09",
            by_topic={"headlines": [_realistic_entry(1, "headlines")]},
            morning_stories=[],
            yesterday_stories=yesterday)

    def test_prompt_has_tier_caps_and_no_le30(self) -> None:
        system, user = self._prompts()
        combined = system + user
        self.assertIn('"tier": "deep|brief"', system)
        self.assertNotIn("<=30", combined)
        self.assertIn("<=24", combined)
        self.assertIn("3 DEEP", user)
        self.assertIn("3 BRIEF", user)
        self.assertIn("empty strings", user)
        for query in ("fact_query", "community_query", "expert_query"):
            self.assertIn(query, user)
        self.assertIn("据 X 报道", user)
        self.assertIn("原样复用 storyline_key", user)

    def test_yesterday_memory_reads_facts_text_max_30_rows_200_chars(self) -> None:
        _system, user = self._prompts()
        self.assertEqual(user.count('"facts_text":'), 30)
        self.assertNotIn("BRIEFONLY", user)
        self.assertIn("old-0", user)
        self.assertNotIn("old-30", user)  # 31st row cut by [:30]
        self.assertIn("F" * 200, user)
        self.assertNotIn("F" * 201, user)
        self.assertIn("2026-12-08-pm:E1", user)


if __name__ == "__main__":
    unittest.main()
