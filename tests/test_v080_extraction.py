"""Articles are read without the menus and teasers around them."""

from __future__ import annotations

import unittest

from scripts.compare_extractors import compare
from src.collectors.url_fetcher import extract_article_text

PARAGRAPHS = "".join(
    f"<p>Paragraph {n}: the regulator explained why lender {n} has to keep more capital until spring, and what follows.</p>"
    for n in range(8))
TEASERS = "".join(f'<li><a href="/{n}">Ten shoes you must buy number {n}</a></li>' for n in range(12))
PAGE = f"""<html><head><title>Capital rules</title></head><body>
<div class="menu"><ul><li><a href="/">Home</a></li><li><a href="/s">Sport</a></li></ul></div>
<div class="content"><h1>Capital rules</h1>{PARAGRAPHS}</div>
<div class="related"><h3>Read also</h3><ul>{TEASERS}</ul></div></body></html>"""


class ExtractionTest(unittest.TestCase):
    def test_teasers_are_left_out(self) -> None:
        texts = compare(PAGE)
        self.assertIn("Paragraph 7", texts["auto"])
        self.assertNotIn("Ten shoes", texts["auto"])
        self.assertIn("Ten shoes", texts["builtin"])

    def test_short_or_broken_pages_use_the_builtin_extraction(self) -> None:
        for page in ("<p>Only one short line of text.</p>", "<html><p>Only one short line of text."):
            with self.subTest(page):
                self.assertEqual(extract_article_text(page), "Only one short line of text.")


if __name__ == "__main__":
    unittest.main()
