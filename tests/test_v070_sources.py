"""Adding, switching and testing sources from the chat."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

import httpx

from src.bot.source_commands import SourceCommands, subscribe_button
from src.collectors.base import FetchError
from src.collectors.feed_discovery import discover_source
from src.collectors.manager import CollectorManager
from src.collectors.rss import RssCollector
from src.config import SourceConfig
from src.source_registry import SourceRegistry
from src.storage.db.core import IntelDatabase
from src.storage.db.raw_repo import RawRepo
from src.storage.db.state_repo import StateRepo

_BODY = "这是一段足够长的正文，用来说明订阅源里确实有可以阅读的内容。" * 20
_FEED = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>'
    + "".join(
        f"<item><title>文章 {number}</title><link>https://blog.example.com/{number}</link>"
        f"<description>{_BODY}</description></item>" for number in range(5))
    + "</channel></rss>"
)
_PAGE = (
    '<html><head><link rel="alternate" type="application/rss+xml" title="Comments" href="/comments/feed">'
    '<link rel="alternate" type="application/rss+xml" title="Posts" href="/feed"></head></html>'
)


def _serve(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/feed":
        return httpx.Response(200, text=_FEED, headers={"content-type": "application/rss+xml", "etag": '"1"'})
    if path == "/plain":
        return httpx.Response(200, text="<html><body>nothing here</body></html>")
    return httpx.Response(200, text=_PAGE)


def _client(handler: Callable[[httpx.Request], httpx.Response] = _serve) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class SourceCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = IntelDatabase(Path(self._tmp.name) / "hub.db")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.raw, self.state = RawRepo(self.db), StateRepo(self.db)
        self.configured = [SourceConfig(source_id="wire", source_type="rss", url="https://blog.example.com/feed")]
        self.manager = CollectorManager(
            self.configured, self.raw, self._ingest, rss_collector=RssCollector(client=_client()),
            validator_store=self.state)
        await self.manager._probe_client.aclose()
        self.manager._probe_client = _client()
        self.addAsyncCleanup(self.manager.close)
        self.registry = SourceRegistry(self.configured, self.state, self.manager.set_sources)
        await self.registry.load()
        self.commands = SourceCommands(self.registry, self.manager, self.raw)
        self.stored: list[str] = []

    async def _ingest(self, item: object) -> tuple[str, int, str | None]:
        self.stored.append(item.source_id)  # type: ignore[attr-defined]
        return "created", len(self.stored), None


class DiscoveryTest(SourceCase):
    async def test_links_become_sources(self) -> None:
        client = _client()
        self.addAsyncCleanup(client.aclose)
        page = await discover_source(client, "https://blog.example.com/post/1")
        self.assertEqual((page.source_type, page.url), ("rss", "https://blog.example.com/feed"))
        self.assertEqual(page, await discover_source(client, "https://blog.example.com/feed"))
        reddit = await discover_source(client, "https://www.reddit.com/r/LocalLLaMA/top")
        self.assertEqual((reddit.source_type, reddit.subreddit), ("reddit", "LocalLLaMA"))
        channel = await discover_source(client, "https://www.youtube.com/channel/UCabcdefghijklmnop")
        self.assertEqual((channel.source_type, channel.channel_id), ("youtube", "UCabcdefghijklmnop"))
        with self.assertRaises(FetchError):
            await discover_source(client, "https://blog.example.com/plain")


class ManageTest(SourceCase):
    async def test_add_shows_samples_then_collects_after_a_topic_is_chosen(self) -> None:
        self.configured.clear()
        self.registry = SourceRegistry([], self.state, self.manager.set_sources)
        self.commands = SourceCommands(self.registry, self.manager, self.raw)
        plan = await self.commands.run("add blog.example.com")
        self.assertIn("文章 0", plan.chunks[0])
        self.assertEqual(self.stored, [])
        self.assertEqual(self.registry.list_all(), [])
        chosen = next(button for row in plan.buttons for button in row if button.command.endswith(" finance"))
        self.assertTrue(chosen.fits)
        saved = await self.commands.run(chosen.command.removeprefix("/sources "))
        self.assertIn("已订阅", saved.chunks[0])
        self.assertTrue(all(button.fits for row in saved.buttons for button in row))
        self.assertIn("过期", (await self.commands.run(chosen.command.removeprefix("/sources "))).chunks[0])

        self.assertEqual((await self.manager.collect_all())["created"], 5)
        [added] = self.registry.list_all()
        self.assertEqual(added.config.topic_hint, "finance")

        # The addition survives a restart and can be undone.
        restarted = SourceRegistry([], self.state, self.manager.set_sources)
        await restarted.load()
        self.assertEqual(restarted.list_all(), [added])
        await SourceCommands(restarted, self.manager, self.raw).run(f"del {added.config.source_id}")
        self.assertEqual(restarted.list_all(), [])
        self.assertEqual((await self.manager.collect_all())["sources_checked"], 0)

    async def test_switching_off_stops_collection_and_survives_a_restart(self) -> None:
        await self.commands.run("off wire")
        self.assertEqual((await self.manager.collect_all())["sources_checked"], 0)
        restarted = SourceRegistry(self.configured, self.state, self.manager.set_sources)
        await restarted.load()
        self.assertIn("停用 1 个", (await SourceCommands(restarted, self.manager, self.raw).run("")).chunks[0])
        await self.commands.run("on wire")
        self.assertEqual((await self.manager.collect_all())["created"], 5)
        self.assertIn("只能停用", (await self.commands.run("del wire")).chunks[0])

    async def test_test_run_stores_nothing_and_does_not_hide_items_later(self) -> None:
        plan = await self.commands.run("test wire")
        self.assertIn("文章 0", plan.chunks[0])
        self.assertEqual(self.stored, [])
        self.assertEqual((await self.manager.collect_all())["created"], 5)
        # Everything is known now, but a test still shows the latest items.
        self.manager.rss.exists_fn = _always_known
        self.assertIn("文章 0", (await self.commands.run("test wire")).chunks[0])
        self.assertIs(self.manager.rss.exists_fn, _always_known)

    async def test_troubled_sources_come_first(self) -> None:
        await self.raw.record_source_attempt("wire", "rss", 1, False, error_msg="HTTP 500")
        plan = await self.commands.run("")
        self.assertIn("异常 1 个", plan.chunks[0])
        self.assertEqual(plan.buttons[0][0].command, "/sources show wire")
        self.assertIn("HTTP 500", (await self.commands.run("show wire")).chunks[0])
        self.assertIn("没有这个信源", (await self.commands.run("show nope")).chunks[0])

    def test_offer_below_a_saved_link(self) -> None:
        self.assertEqual(subscribe_button("https://a.com/x").command, "/sources add https://a.com/x")
        long = subscribe_button("https://a.com/" + "x" * 80)
        self.assertEqual(long.command, "/sources add https://a.com/")


async def _always_known(_hash: str) -> bool:
    return True


if __name__ == "__main__":
    unittest.main()
