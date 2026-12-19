"""Offline tests for L0 strict same-event matching and UK previous-issue keys."""

from __future__ import annotations

import unittest

from src.common.story_match import (
    GENERIC_ENTITIES,
    RATIO_THRESHOLD_ONE_ENTITY,
    RATIO_THRESHOLD_TWO_ENTITIES,
    entity_tokens,
    headline_ratio,
    is_same_event,
    previous_issue_key,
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

    def test_two_shared_entities_with_low_ratio_matches(self) -> None:
        # Headlines share very little text, but two non-generic entities are shared.
        a = _sig("Acme Corp and Globex open new factory", entities=["Acme Corp", "Globex"])
        b = _sig("Regulator questions Acme Corp and Globex on pricing", entities=["Acme Corp", "Globex"])
        ratio = headline_ratio(a["headline"], b["headline"])
        self.assertGreaterEqual(ratio, RATIO_THRESHOLD_TWO_ENTITIES)
        self.assertLess(ratio, RATIO_THRESHOLD_ONE_ENTITY)
        self.assertTrue(is_same_event(a, b))

    def test_two_shared_entities_with_ratio_below_threshold_does_not_match(self) -> None:
        a = _sig("Acme Corp bids for Initech", entities=["Acme Corp", "Initech"])
        b = _sig("Completely unrelated report on Initech and Acme Corp", entities=["Acme Corp", "Initech"])
        ratio = headline_ratio(a["headline"], b["headline"])
        self.assertLess(ratio, RATIO_THRESHOLD_TWO_ENTITIES)
        self.assertFalse(is_same_event(a, b))

    def test_one_shared_entity_with_high_ratio_matches(self) -> None:
        a = _sig("Acme Corp posts record quarterly profit", entities=["Acme Corp"])
        b = _sig("Acme Corp posts record quarterly profit", entities=["Acme Corp"])
        self.assertGreaterEqual(headline_ratio(a["headline"], b["headline"]), RATIO_THRESHOLD_ONE_ENTITY)
        self.assertTrue(is_same_event(a, b))

    def test_one_shared_entity_with_medium_ratio_does_not_match(self) -> None:
        a = _sig("Acme Corp opens new factory in Northshire", entities=["Acme Corp"])
        b = _sig("Acme Corp recalls kitchen kettle in Southshire", entities=["Acme Corp"])
        ratio = headline_ratio(a["headline"], b["headline"])
        self.assertGreaterEqual(ratio, RATIO_THRESHOLD_TWO_ENTITIES)
        self.assertLess(ratio, RATIO_THRESHOLD_ONE_ENTITY)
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
