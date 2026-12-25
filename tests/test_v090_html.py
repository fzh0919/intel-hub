"""0.9.0: the HTML edition is a short view that opens on demand and links back to the bot."""

from __future__ import annotations

import re
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx

from src.bot.commands import _START_LINK_RE
from src.bot.telegram_client import TelegramClient
from src.pipeline.html_renderer import render_evening_html, render_morning_html
from src.pipeline.html_script import EDITORIAL_JS, THEME_JS
from src.pipeline.html_styles import EDITORIAL_CSS

LONG = "央行宣布降息二十五个基点。" + "委员会的分歧比市场预期更大，纪要显示三位委员反对。" * 12


def _story(code: str, **extra: Any) -> dict[str, Any]:
    return {"story_code": code, "topic": "finance", "headline": f"标题{code}", "facts_text": LONG,
            "links": [["Reuters", "https://example.com/a"]], **extra}


def _evening(*stories: dict[str, Any], bot_username: str = "intel_test_bot") -> str:
    return render_evening_html(
        run_key="2026-12-24-pm", target_date="2026-12-24", stories=list(stories), entries_by_id={},
        funnel_stats=None, font_css="", bot_username=bot_username)


def _article(html: str, code: str) -> str:
    return html.split(f'id="story-{code}">', 1)[1].split("</article>", 1)[0]


class ShortViewTests(unittest.TestCase):
    def test_a_story_shows_one_sentence_until_it_is_opened(self) -> None:
        shown, folded = _article(_evening(_story("E1")), "E1").split('<details class="more">', 1)
        self.assertIn("央行宣布降息二十五个基点。", shown)
        self.assertNotIn("委员会的分歧", shown)
        self.assertIn("委员会的分歧", folded)
        self.assertRegex(folded, r"展开全文 · 约 \d+ 分钟")

    def test_a_short_brief_is_not_folded(self) -> None:
        html = _evening(_story("E1", tier="brief", facts_text="一句话就说完。"))
        self.assertNotIn("<details", _article(html, "E1"))

    def test_the_overview_gives_a_sentence_for_each_lead(self) -> None:
        html = render_morning_html(
            run_key="2026-12-24-am", target_date="2026-12-24",
            sections=[{"topic": "finance", "items": [{"story_code": "M1", "headline": "早报一", "brief": LONG}]}],
            stories=[_story("M1", brief=LONG)], entries_by_id={}, funnel_stats=None, font_css="")
        lead = html.split('class="lead-list"', 1)[1].split("</ol>", 1)[0]
        self.assertIn('<span class="lead-text">央行宣布降息二十五个基点。</span>', lead)

    def test_a_followed_story_says_why_it_is_here(self) -> None:
        html = _evening(_story("E1", enrichment_stats={"followed": "<英伟达>"}))
        self.assertIn("因为你关注&lt;英伟达&gt;", _article(html, "E1"))


class NavigationTests(unittest.TestCase):
    def test_stories_link_to_their_neighbours(self) -> None:
        html = _evening(_story("E1"), _story("E2"), _story("E3"))
        self.assertNotIn("上一条", _article(html, "E1"))
        self.assertIn('href="#story-E2"', _article(html, "E1"))
        self.assertIn('href="#story-E1"', _article(html, "E2"))
        self.assertIn('href="#story-E3"', _article(html, "E2"))
        self.assertNotIn("下一条", _article(html, "E3"))

    def test_bot_links_carry_the_issue_and_the_story(self) -> None:
        html = _evening(_story("E1"))
        payloads = re.findall(r"https://t\.me/intel_test_bot\?start=([\w-]+)", html)
        self.assertEqual(payloads, ["2026-12-23-pm", "2026-12-24-pm_E1"])
        for payload in payloads:
            self.assertIsNotNone(_START_LINK_RE.match(payload))
            self.assertLessEqual(len(payload), 64)

    def test_without_a_bot_name_only_the_command_is_offered(self) -> None:
        html = _evening(_story("E1"), bot_username="")
        self.assertNotIn("t.me", html)
        self.assertIn('data-cmd="/ask 2026-12-24 E1"', html)

    def test_start_links_reject_anything_else(self) -> None:
        for payload in ("", "hello", "2026-12-24", "2026-12-24-pm_X1", "2026-12-24-pm_E1;drop"):
            self.assertIsNone(_START_LINK_RE.match(payload))


class ReadabilityTests(unittest.TestCase):
    def test_no_text_is_smaller_than_twelve_pixels(self) -> None:
        sizes = [float(size) for size in re.findall(r"font-size:\s*([\d.]+)rem", EDITORIAL_CSS)]
        self.assertGreaterEqual(min(sizes), 0.75)

    def test_theme_follows_the_system_and_print_opens_everything(self) -> None:
        self.assertIn("prefers-color-scheme: dark", EDITORIAL_CSS)
        self.assertIn("if (theme) root.setAttribute('data-theme', theme)", THEME_JS)
        self.assertIn("beforeprint", EDITORIAL_JS)
        self.assertIn("@media print", EDITORIAL_CSS)


class BotNameTests(unittest.IsolatedAsyncioTestCase):
    async def _names(self, handler: Any) -> list[str]:
        client = TelegramClient("123:abc", transport=httpx.MockTransport(handler), sleep_fn=AsyncMock())
        try:
            return [await client.get_username(), await client.get_username()]
        finally:
            await client.close()

    async def test_the_name_is_looked_up_once(self) -> None:
        calls = SimpleNamespace(count=0)

        def handler(_request: httpx.Request) -> httpx.Response:
            calls.count += 1
            return httpx.Response(200, json={"ok": True, "result": {"username": "intel_test_bot"}})

        self.assertEqual(await self._names(handler), ["intel_test_bot"] * 2)
        self.assertEqual(calls.count, 1)

    async def test_an_unreachable_bot_gives_no_name(self) -> None:
        self.assertEqual(await self._names(lambda _request: httpx.Response(502, text="bad")), ["", ""])


if __name__ == "__main__":
    unittest.main()
