"""Offline tests for L0 strict same-event matching and UK previous-issue keys."""

from __future__ import annotations

import unittest

from src.common.story_match import (
    GENERIC_ENTITIES,
    RATIO_THRESHOLD_ONE_ENTITY,
    entity_tokens,
    headline_ratio,
    is_same_event,
    previous_issue_key,
    shared_entity_count,
)


def _sig(headline: str, storyline_key: str = "", entities: list[str] | None = None) -> dict:
    return {"headline": headline, "storyline_key": storyline_key, "entities": entities or []}


class StoryMatchTests(unittest.TestCase):
    def test_same_storyline_key_matches_case_and_whitespace_insensitively(self) -> None:
        a = _sig("Alpha headline one", "  Quarterly-Line-A  ")
        b = _sig("Completely different headline", "quarterly-line-a")
        self.assertTrue(is_same_event(a, b))

    def test_empty_storyline_key_never_matches_alone(self) -> None:
        a = _sig("Alpha headline", "   ")
        b = _sig("Alpha headline", "")
        self.assertFalse(is_same_event(a, b))

    def test_shared_storyline_without_headline_or_entity_still_matches(self) -> None:
        a = _sig("Headline A", "story-line-1")
        b = _sig("Unrelated words entirely", "story-line-1")
        self.assertTrue(is_same_event(a, b))

    def test_two_shared_entities_with_medium_ratio_no_longer_match(self) -> None:
        # Precision-first: medium headline overlap is left to the LLM even with two entities.
        a = _sig("Acme Corp and Globex open new factory", entities=["Acme Corp", "Globex"])
        b = _sig("Regulator questions Acme Corp and Globex on pricing", entities=["Acme Corp", "Globex"])
        self.assertLess(headline_ratio(a["headline"], b["headline"]), RATIO_THRESHOLD_ONE_ENTITY)
        self.assertFalse(is_same_event(a, b))

    def test_canonical_and_display_name_count_as_one_entity(self) -> None:
        ents = [{"canonical_id": "ACME", "display_name": "Acme Corp"},
                {"canonical_id": "UNITED_STATES", "display_name": "United States"}]
        self.assertEqual(shared_entity_count(ents, ents), 1)
        a = {"headline": "Acme Corp 发布生物学猜想资助计划", "storyline_key": "", "entities": ents}
        b = {"headline": "Acme Corp 屏蔽预训练研究请求", "storyline_key": "", "entities": ents}
        self.assertFalse(is_same_event(a, b))

    def test_canonical_generic_ids_are_filtered(self) -> None:
        self.assertEqual(entity_tokens([{"canonical_id": "UNITED_STATES", "display_name": "US"},
                                        {"canonical_id": "EUROPEAN-UNION", "display_name": ""}]), set())

    def test_leading_attribution_does_not_inflate_similarity(self) -> None:
        plain = headline_ratio("零售销量增长 0.3%", "建筑公司串标影响逾千个项目")
        attributed = headline_ratio("据 Example News 报道，零售销量增长 0.3%",
                                    "据 Example News 报道，建筑公司串标影响逾千个项目")
        self.assertEqual(plain, attributed)
        self.assertEqual(headline_ratio("据 Example Wire 报道，Acme 收购 Globex", "Acme 收购 Globex"), 1.0)

    def test_distinct_bills_sharing_actor_do_not_merge(self) -> None:
        a = _sig("众议院通过限制进口汽车法案，送交总统", entities=["Jane Doe", "House of Delegates"])
        b = _sig("国家公园追加36亿拨款法案送交总统", entities=["Jane Doe", "House of Delegates"])
        self.assertLess(headline_ratio(a["headline"], b["headline"]), RATIO_THRESHOLD_ONE_ENTITY)
        self.assertFalse(is_same_event(a, b))

    def test_one_shared_entity_with_high_ratio_matches(self) -> None:
        a = _sig("Acme Corp posts record quarterly profit", entities=["Acme Corp"])
        b = _sig("Acme Corp posts record quarterly profit", entities=["Acme Corp"])
        self.assertGreaterEqual(headline_ratio(a["headline"], b["headline"]), RATIO_THRESHOLD_ONE_ENTITY)
        self.assertTrue(is_same_event(a, b))

    def test_one_shared_entity_with_medium_ratio_does_not_match(self) -> None:
        a = _sig("Acme Corp opens new factory in Northshire", entities=["Acme Corp"])
        b = _sig("Acme Corp recalls kitchen kettle in Southshire", entities=["Acme Corp"])
        self.assertLess(headline_ratio(a["headline"], b["headline"]), RATIO_THRESHOLD_ONE_ENTITY)
        self.assertFalse(is_same_event(a, b))

    def test_same_company_counter_example_three_items_not_same_event(self) -> None:
        items = [
            _sig("Acme Corp posts record quarterly profit", entities=["Acme Corp"]),
            _sig("Acme Corp recalls electric kettle in Europe", entities=["Acme Corp"]),
            _sig("Acme Corp names new chief executive", entities=["Acme Corp"]),
        ]
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                self.assertFalse(
                    is_same_event(items[i], items[j]),
                    f"same company items {i} and {j} must not match: "
                    f"{headline_ratio(items[i]['headline'], items[j]['headline'])}",
                )

    def test_generic_entity_filtering(self) -> None:
        tokens = entity_tokens(sorted(GENERIC_ENTITIES))
        self.assertEqual(tokens, set())
        a = _sig(
            "Minister speaks about trade tariffs",
            entities=["United States", "China"],
        )
        b = _sig(
            "Minister speaks about trade tariffs",
            entities=["United States", "China"],
        )
        self.assertFalse(is_same_event(a, b))
        # Entity dicts contribute both canonical_id and display_name.
        dict_tokens = entity_tokens(
            [
                {"canonical_id": "ACME", "display_name": "Acme Corp"},
                {"canonical_id": "US", "display_name": "United States"},
            ]
        )
        self.assertEqual(dict_tokens, {"acme", "acme corp"})

    def test_headline_ratio_ignores_case_whitespace_and_punctuation(self) -> None:
        self.assertEqual(headline_ratio("Acme Corp: Profit Up!", "acme   corp profit up"), 1.0)
        self.assertEqual(headline_ratio("", "anything"), 0.0)

    def test_previous_issue_key_uses_uk_calendar_including_dst(self) -> None:
        self.assertEqual(previous_issue_key("2026-12-19", "pm"), "2026-12-18-pm")
        self.assertEqual(previous_issue_key("2026-12-19", "am"), "2026-12-18-am")
        # UK spring-forward and fall-back days stay calendar-adjacent.
        self.assertEqual(previous_issue_key("2026-03-29", "pm"), "2026-03-28-pm")
        self.assertEqual(previous_issue_key("2026-10-25", "pm"), "2026-10-24-pm")
        # Year boundary.
        self.assertEqual(previous_issue_key("2026-01-01", "pm"), "2025-12-31-pm")
        with self.assertRaises(ValueError):
            previous_issue_key("2026-12-19", "evening")
        with self.assertRaises(ValueError):
            previous_issue_key("not-a-date", "pm")


if __name__ == "__main__":
    unittest.main()
