"""Offline unit tests for L2 Golden Four collectors, SSRF guard, and circuit breaker."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpcore
import httpx
from youtube_transcript_api import IpBlocked, NoTranscriptFound, TranscriptsDisabled

from src.collectors.base import CollectorRateLimitError, FetchError, SSRFError, compute_cooldown_ms
from src.collectors.github_rising import GitHubRisingCollector
from src.collectors.manager import CollectorManager
from src.collectors.reddit_hn import MAX_THREAD_CHARS, CommentNode, RedditHnCollector, passes_maturity_gate, serialize_thread
from src.collectors.rss import RssCollector
from src.collectors.url_fetcher import (
    SafeAsyncHTTPTransport,
    SafeNetworkBackend,
    UrlFetcher,
    _map_httpcore_exception,
    _SafeAsyncResponseStream,
    safe_get_with_redirects,
    validate_public_url,
)
from src.collectors.youtube import YouTubeCollector, serialize_transcript
from src.config import SourceConfig
from src.engine.dedup import DedupService
from src.storage.db.core import IntelDatabase
from src.storage.db.raw_repo import RawRepo


class _FakeSnippet:
    def __init__(self, text: str, start: float) -> None:
        self.text = text
        self.start = start
        self.duration = 4.0


class TestUrlFetcherAndSSRF(unittest.IsolatedAsyncioTestCase):
    def test_validate_public_url_blocks_internal_targets(self) -> None:
        bad_urls = [
            "file:///etc/passwd",
            "ftp://example.com/a",
            "https://user:pass@example.com/",
            "https://example.com:8443/api",
            "http://ops-notify/alert",
            "http://localhost/health",
            "http://127.0.0.1/admin",
            "http://192.168.1.10/status",
            "http://100.64.0.5/tailscale",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:192.168.0.1]/",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(SSRFError):
                    validate_public_url(url)

        self.assertEqual(validate_public_url("https://example.com/news"), "https://example.com/news")

    async def test_safe_network_backend_blocks_dns_rebinding_and_pins_ipv4(self) -> None:
        backend = SafeNetworkBackend()

        async def fake_rebind(self_loop, host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with patch.object(asyncio.BaseEventLoop, "getaddrinfo", new=fake_rebind):
            with self.assertRaises(SSRFError):
                await backend.resolve_and_validate("evil-rebind.example.com", 443)

        async def fake_cgnat(self_loop, host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.10.1", port))]

        with patch.object(asyncio.BaseEventLoop, "getaddrinfo", new=fake_cgnat):
            with self.assertRaises(SSRFError):
                await backend.resolve_and_validate("tailscale-node.example.com", 443)

        async def fake_dual_stack(self_loop, host, port, **kwargs):
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            ]

        with patch.object(asyncio.BaseEventLoop, "getaddrinfo", new=fake_dual_stack):
            ips = await backend.resolve_and_validate("example.com", 443)
            self.assertEqual(ips, ["93.184.216.34", "2606:4700:4700::1111"])

    async def test_url_fetcher_redirects_size_cap_and_html_extract(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/redir-internal":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:8100/api/v1/health"})
            if request.url.path == "/huge":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"x" * (2 * 1024 * 1024 + 10))
            if request.url.path == "/pdf":
                return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.4")
            html = """
            <html><head>
              <title>Chip Report</title>
              <script type="application/ld+json">{"datePublished": "2026-12-01T10:00:00Z"}</script>
            </head><body>
              <nav>Home Pricing Login</nav>
              <article><p>CoWoS packaging capacity expands 40% in 2027 as hyperscalers lock wafer supply across fabs worldwide.</p>
              <p>Additional foundry commentary confirms HBM4 integration milestones remain on schedule for major AI accelerators.</p></article>
              <footer>Copyright 2026</footer>
            </body></html>
            """
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=html)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        fetcher = UrlFetcher(client=client)
        try:
            with self.assertRaises(SSRFError):
                await fetcher.fetch_url("https://example.com/redir-internal")
            with self.assertRaises(FetchError):
                await fetcher.fetch_url("https://example.com/huge")
            with self.assertRaises(FetchError):
                await fetcher.fetch_url("https://example.com/pdf")

            item = await fetcher.fetch_url("https://example.com/article", topic_hint="finance")
            self.assertEqual(item.title, "Chip Report")
            self.assertFalse(item.published_at_estimated)
            self.assertIn("CoWoS packaging capacity", item.raw_text)
            self.assertNotIn("Pricing Login", item.raw_text)
        finally:
            await client.aclose()

    async def test_response_stream_maps_httpcore_errors_but_passes_ssrf_through(self) -> None:
        class _RaisingStream:
            def __init__(self, exc: BaseException) -> None:
                self._exc = exc

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise self._exc

            async def aclose(self) -> None:
                return None

        with self.assertRaises(httpx.ReadTimeout):
            async for _ in _SafeAsyncResponseStream(_RaisingStream(httpcore.ReadTimeout("read timed out"))):
                pass

        with self.assertRaises(SSRFError):
            async for _ in _SafeAsyncResponseStream(_RaisingStream(SSRFError("blocked"))):
                pass

    def test_map_httpcore_exception_table(self) -> None:
        cases = [
            (httpcore.ConnectTimeout("x"), httpx.ConnectTimeout),
            (httpcore.ReadTimeout("x"), httpx.ReadTimeout),
            (httpcore.WriteTimeout("x"), httpx.WriteTimeout),
            (httpcore.PoolTimeout("x"), httpx.PoolTimeout),
            (httpcore.ConnectError("x"), httpx.ConnectError),
            (httpcore.ReadError("x"), httpx.ReadError),
            (httpcore.WriteError("x"), httpx.WriteError),
            (httpcore.RemoteProtocolError("x"), httpx.RemoteProtocolError),
            (httpcore.LocalProtocolError("x"), httpx.LocalProtocolError),
            (httpcore.UnsupportedProtocol("x"), httpx.UnsupportedProtocol),
            (httpcore.ProxyError("x"), httpx.ProxyError),
        ]
        for exc, expected in cases:
            with self.subTest(core=type(exc).__name__):
                mapped = _map_httpcore_exception(exc)
                self.assertIsInstance(mapped, expected)
        self.assertIsNone(_map_httpcore_exception(SSRFError("blocked")))

    async def test_transport_request_side_maps_httpcore_read_timeout(self) -> None:
        class _FailingPool:
            async def handle_async_request(self, req):
                raise httpcore.ReadTimeout("pool read timeout")

            async def aclose(self) -> None:
                return None

        transport = SafeAsyncHTTPTransport()
        transport._pool = _FailingPool()
        try:
            with self.assertRaises(httpx.ReadTimeout):
                await transport.handle_async_request(httpx.Request("GET", "https://example.com/"))
        finally:
            await transport.aclose()

    async def test_redirect_strips_auth_headers_on_cross_origin_only(self) -> None:
        seen: list[tuple[str, str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/start":
                return httpx.Response(302, headers={"Location": "https://other.example.com/final"})
            if request.url.path == "/same":
                return httpx.Response(302, headers={"Location": "/final"})
            seen.append(
                (
                    request.url.host,
                    request.headers.get("authorization", ""),
                    request.headers.get("cookie", ""),
                )
            )
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html><body>ok</body></html>")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            await safe_get_with_redirects(
                client,
                "https://example.com/start",
                headers={"Authorization": "Bearer secret", "Cookie": "sid=1"},
            )
            self.assertEqual(seen[-1][0], "other.example.com")
            self.assertEqual(seen[-1][1], "")
            self.assertEqual(seen[-1][2], "")

            await safe_get_with_redirects(
                client,
                "https://example.com/same",
                headers={"Authorization": "Bearer secret", "Cookie": "sid=1"},
            )
            self.assertEqual(seen[-1][0], "example.com")
            self.assertEqual(seen[-1][1], "Bearer secret")
            self.assertEqual(seen[-1][2], "sid=1")
        finally:
            await client.aclose()

    async def test_dns_oserror_maps_to_httpcore_connect_error(self) -> None:
        backend = SafeNetworkBackend()

        async def failing_dns(*args, **kwargs):
            raise socket.gaierror(-2, "Name or service not known")

        with patch.object(asyncio.BaseEventLoop, "getaddrinfo", new=failing_dns):
            with self.assertRaises(httpcore.ConnectError):
                await backend.resolve_and_validate("missing.example.com", 443)

    async def test_connect_tcp_multi_ip_fallback_shares_deadline(self) -> None:
        class _Inner:
            def __init__(self) -> None:
                self.calls: list[tuple[str, float | None]] = []

            async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                self.calls.append((host, timeout))
                if host == "93.184.216.34":
                    raise httpcore.ConnectError("connection refused")
                return "stream"

            async def sleep(self, seconds: float) -> None:
                return None

        inner = _Inner()
        backend = SafeNetworkBackend()
        backend._inner = inner

        async def fake_resolve(host: str, port: int) -> list[str]:
            return ["93.184.216.34", "93.184.216.35"]

        backend.resolve_and_validate = fake_resolve  # type: ignore[method-assign]
        stream = await backend.connect_tcp("example.com", 443, timeout=9.0)
        self.assertEqual(stream, "stream")
        self.assertEqual([c[0] for c in inner.calls], ["93.184.216.34", "93.184.216.35"])
        self.assertLessEqual(float(inner.calls[0][1] or 0.0), 4.5 + 1e-6)
        self.assertGreater(float(inner.calls[1][1] or 0.0), 0.0)

        calls_before = len(inner.calls)
        clock = iter([0.0, 0.1, 1000.0])

        def fake_clock() -> float:
            return next(clock)

        with patch("src.collectors.http_safe.time.monotonic", side_effect=fake_clock):
            with self.assertRaises(httpcore.ConnectError):
                await backend.connect_tcp("example.com", 443, timeout=3.0)
        self.assertEqual(len(inner.calls) - calls_before, 1)

    async def test_connect_tcp_raises_last_error_when_all_ips_fail(self) -> None:
        class _Inner:
            async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                raise httpcore.ConnectTimeout(f"timeout {host}")

            async def sleep(self, seconds: float) -> None:
                return None

        backend = SafeNetworkBackend()
        backend._inner = _Inner()

        async def fake_resolve(host: str, port: int) -> list[str]:
            return ["93.184.216.1", "93.184.216.2", "93.184.216.3"]

        backend.resolve_and_validate = fake_resolve  # type: ignore[method-assign]
        with self.assertRaises(httpcore.ConnectTimeout):
            await backend.connect_tcp("example.com", 443, timeout=None)


class TestRssYouTubeRedditHn(unittest.IsolatedAsyncioTestCase):
    async def test_rss_etag_304_and_404_permanent(self) -> None:
        atom = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Tech Blog</title>
          <entry>
            <id>tag:1</id>
            <title>SQLite FTS5 Notes</title>
            <link href="https://example.org/sqlite-fts5"/>
            <published>2026-12-06T09:00:00Z</published>
            <content type="html">&lt;p&gt;Trigram tokenization inside SQLite FTS5 handles mixed Chinese and English text efficiently.&lt;/p&gt;</content>
          </entry>
        </feed>"""
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if request.url.path == "/missing.xml":
                return httpx.Response(404)
            if request.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304, headers={"ETag": '"v1"'})
            return httpx.Response(200, headers={"Content-Type": "application/atom+xml", "ETag": '"v1"'}, text=atom)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        collector = RssCollector(client=client)
        src = SourceConfig(source_id="rss_tech", source_type="rss", url="https://example.org/feed.xml", topic_hint="tech_ai")
        try:
            items1 = await collector.collect(src, now_ms=1_796_550_000_000)
            self.assertEqual(len(items1), 1)
            self.assertIn("Trigram tokenization", items1[0].raw_text)
            items2 = await collector.collect(src, now_ms=1_796_553_600_000)
            self.assertEqual(items2, [])
            self.assertEqual(calls, 2)

            bad_src = SourceConfig(source_id="rss_404", source_type="rss", url="https://example.org/missing.xml")
            with self.assertRaises(FetchError) as ctx:
                await collector.collect(bad_src)
            self.assertTrue(ctx.exception.permanent)
        finally:
            await client.aclose()

    async def test_rss_exists_fn_skips_full_text_fetch(self) -> None:
        from src.common.url_norm import hash_canonical_url

        atom = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>News</title>
          <entry>
            <id>tag:old</id>
            <title>Old Article</title>
            <link href="https://example.org/old-story?utm_source=rss"/>
            <published>2026-12-06T08:00:00Z</published>
            <summary>Short summary</summary>
          </entry>
          <entry>
            <id>tag:new</id>
            <title>New Article</title>
            <link href="https://example.org/new-story"/>
            <published>2026-12-06T09:00:00Z</published>
            <summary>Short summary</summary>
          </entry>
        </feed>"""
        fetched_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            fetched_paths.append(request.url.path)
            if request.url.path == "/feed.xml":
                return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=atom)
            html = "<html><body><article><p>Fresh full article body with plenty of useful signal for downstream extraction.</p></article></body></html>"
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=html)

        known_hash = hash_canonical_url("https://example.org/old-story")

        async def fake_exists(url_hash: str) -> bool:
            return url_hash == known_hash

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        fetcher = UrlFetcher(client=client)
        collector = RssCollector(client=client, url_fetcher=fetcher, exists_fn=fake_exists)
        src = SourceConfig(
            source_id="rss_news",
            source_type="rss",
            url="https://example.org/feed.xml",
            topic_hint="finance",
            fetch_full_text=True,
        )
        try:
            items = await collector.collect(src, now_ms=1_796_550_000_000)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].url, "https://example.org/new-story")
            self.assertIn("Fresh full article body", items[0].raw_text)
            self.assertEqual(fetched_paths, ["/feed.xml", "/new-story"])
        finally:
            await client.aclose()

        default_rss = RssCollector()
        try:
            self.assertIn("intel-hub/", default_rss._client.headers.get("user-agent", ""))
            self.assertIn("application/rss+xml", default_rss._client.headers.get("accept", ""))
        finally:
            await default_rss.close()

    async def test_rss_full_text_replacement_guard_never_degrades_summary(self) -> None:
        atom = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>tag:guard</id>
            <title>Guard Test</title>
            <link href="https://example.org/guard-story"/>
            <published>2026-12-06T09:00:00Z</published>
            <summary>This long RSS summary carries substantially more detail than the stub full-text fetch returns.</summary>
          </entry>
        </feed>"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=atom)

        class _ShortFetcher:
            async def fetch_url(self, *args, **kwargs):
                from src.common.schemas import CollectedItem

                return CollectedItem(
                    source_type="rss",
                    source_id="rss_guard",
                    url="https://example.org/guard-story",
                    title="Guard Test",
                    published_at_ms=1,
                    raw_text="tiny",
                )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        collector = RssCollector(client=client, url_fetcher=_ShortFetcher())  # type: ignore[arg-type]
        src = SourceConfig(
            source_id="rss_guard",
            source_type="rss",
            url="https://example.org/feed.xml",
            fetch_full_text=True,
        )
        try:
            items = await collector.collect(src, now_ms=1_796_550_000_000)
            self.assertEqual(len(items), 1)
            self.assertIn("substantially more detail", items[0].raw_text)
            self.assertNotEqual(items[0].raw_text.strip(), "tiny")
        finally:
            await client.aclose()

    async def test_youtube_etag_invalidated_on_defer_and_truncation(self) -> None:
        feed = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <yt:videoId>vidA0000001</yt:videoId>
            <title>Older Ready Video</title>
            <link href="https://www.youtube.com/watch?v=vidA0000001"/>
            <published>2026-12-05T08:00:00Z</published>
          </entry>
          <entry>
            <yt:videoId>vidB0000002</yt:videoId>
            <title>Second Older Ready Video</title>
            <link href="https://www.youtube.com/watch?v=vidB0000002"/>
            <published>2026-12-05T09:00:00Z</published>
          </entry>
        </feed>"""
        fresh_feed = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <yt:videoId>vidC0000003</yt:videoId>
            <title>Fresh Awaiting Captions</title>
            <link href="https://www.youtube.com/watch?v=vidC0000003"/>
            <published>2026-12-06T11:45:00Z</published>
          </entry>
        </feed>"""

        class ReadyApi:
            def fetch(self, video_id: str, languages=()):
                return [_FakeSnippet("Semiconductor capacity commentary remains constructive.", 3.0)]

        class DeferApi:
            def fetch(self, video_id: str, languages=()):
                raise NoTranscriptFound(video_id, list(languages), {})

        state = {"payload": feed}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "application/xml", "ETag": '"v1"'}, text=state["payload"])

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        src = SourceConfig(source_id="yt_etag", source_type="youtube", channel_id="UC1234567890")
        feed_key = ("yt_etag", "https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890")
        now_ms = 1_796_558_400_000
        yt = YouTubeCollector(
            client=client,
            transcript_api_factory=ReadyApi,
            jitter_range=(0.0, 0.0),
            max_videos_per_tick=1,
        )
        try:
            yt._feeds._known[feed_key] = ('"v1"', None)
            items = await yt.collect(src, now_ms=now_ms)
            self.assertEqual(len(items), 1)
            self.assertEqual(yt._feeds._known[feed_key], (None, None))

            state["payload"] = fresh_feed
            yt_defer = YouTubeCollector(
                client=client,
                transcript_api_factory=DeferApi,
                jitter_range=(0.0, 0.0),
            )
            yt_defer._feeds._known[feed_key] = ('"v1"', None)
            self.assertEqual(await yt_defer.collect(src, now_ms=now_ms), [])
            self.assertEqual(yt_defer._feeds._known[feed_key], (None, None))
            self.assertNotIn("vidC0000003", yt_defer._permanent_skip_ids)
        finally:
            await client.aclose()

    async def test_youtube_transcript_resilience_and_skip_semantics(self) -> None:
        yt_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <yt:videoId>vid11111111</yt:videoId>
            <title>Fresh No Captions</title>
            <link href="https://www.youtube.com/watch?v=vid11111111"/>
            <published>2026-12-06T11:30:00Z</published>
          </entry>
          <entry>
            <yt:videoId>vid22222222</yt:videoId>
            <title>Disabled Captions</title>
            <link href="https://www.youtube.com/watch?v=vid22222222"/>
            <published>2026-12-05T10:00:00Z</published>
          </entry>
          <entry>
            <yt:videoId>vid33333333</yt:videoId>
            <title>Valid Semiconductor Video</title>
            <link href="https://www.youtube.com/watch?v=vid33333333"/>
            <published>2026-12-05T08:00:00Z</published>
            <author><name>SemiChannel</name></author>
          </entry>
        </feed>"""

        def rss_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "application/xml"}, text=yt_xml)

        class FakeApi:
            def fetch(self, video_id: str, languages=()):
                if video_id == "vid11111111":
                    raise NoTranscriptFound(video_id, list(languages), {})
                if video_id == "vid22222222":
                    raise TranscriptsDisabled(video_id)
                return [
                    _FakeSnippet("[Music] Welcome to this semiconductor supply chain breakdown.", 5.0),
                    _FakeSnippet("TSMC packaging utilization remains above ninety-five percent.", 12.0),
                ]

        client = httpx.AsyncClient(transport=httpx.MockTransport(rss_handler), follow_redirects=False)
        yt = YouTubeCollector(client=client, transcript_api_factory=FakeApi, jitter_range=(0.0, 0.0))
        src = SourceConfig(source_id="yt_semi", source_type="youtube", channel_id="UC1234567890", topic_hint="finance")
        # 2026-12-06T12:00:00Z -> vid1 is 30m old (<2h defer), vid2 is >24h old
        now_ms = 1_796_558_400_000
        try:
            items = await yt.collect(src, now_ms=now_ms)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].external_id, "vid33333333")
            self.assertIn("[00:05]", items[0].raw_text)
            self.assertNotIn("[Music]", items[0].raw_text)
            self.assertNotIn("vid11111111", yt._permanent_skip_ids)
            self.assertIn("vid22222222", yt._permanent_skip_ids)

            class BlockedApi:
                def fetch(self, video_id: str, languages=()):
                    raise IpBlocked(video_id)

            yt_blocked = YouTubeCollector(client=client, transcript_api_factory=BlockedApi, jitter_range=(0.0, 0.0))
            with self.assertRaises(CollectorRateLimitError):
                await yt_blocked.collect(src, now_ms=now_ms)
        finally:
            await client.aclose()

    async def test_reddit_hn_maturity_gate_and_comment_budget(self) -> None:
        now_ms = 1_796_558_400_000
        src_reddit = SourceConfig(
            source_id="r_test", source_type="reddit", subreddit="LocalLLaMA", min_age_minutes=45, min_comments=10, min_score=30
        )
        self.assertFalse(passes_maturity_gate(src_reddit, created_at_ms=now_ms - 20 * 60_000, now_ms=now_ms, num_comments=50, score=200))
        self.assertTrue(passes_maturity_gate(src_reddit, created_at_ms=now_ms - 60 * 60_000, now_ms=now_ms, num_comments=12, score=5))
        self.assertTrue(passes_maturity_gate(src_reddit, created_at_ms=now_ms - 250 * 60_000, now_ms=now_ms, num_comments=1, score=2))

        huge_comments = [
            CommentNode(author=f"user{i}", body="Detailed rebuttal argument " * 60, score=100 - i)
            for i in range(25)
        ]
        serialized = serialize_thread(
            source_label="r/LocalLLaMA",
            title="Test Thread",
            score=120,
            num_comments=40,
            external_url="https://example.org/paper",
            discussion_url="https://www.reddit.com/r/LocalLLaMA/comments/xyz",
            op_text="OP body " * 200,
            comments=huge_comments,
        )
        self.assertLessEqual(len(serialized), MAX_THREAD_CHARS)
        self.assertIn("[C#1 | user0 | score=100]", serialized)

        def hn_handler(request: httpx.Request) -> httpx.Response:
            if "search" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "hits": [
                            {
                                "objectID": "999001",
                                "title": "Show HN: Fast SQLite",
                                "url": "https://example.org/sqlite",
                                "author": "alice",
                                "points": 88,
                                "num_comments": 24,
                                "created_at_i": (now_ms - 90 * 60_000) // 1000,
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "children": [
                        {
                            "type": "comment",
                            "author": "bob",
                            "text": "<p>Benchmarks look solid under WAL mode with busy_timeout=5000.</p>",
                            "children": [],
                        }
                    ]
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(hn_handler), follow_redirects=False)
        hn = RedditHnCollector(client=client, pace_sec=0.0)
        try:
            items = await hn.collect(SourceConfig(source_id="hn_fp", source_type="hn", topic_hint="tech_ai"), now_ms=now_ms)
            self.assertEqual(len(items), 1)
            self.assertIn("[C#1 | bob]", items[0].raw_text)
            self.assertIn("WAL mode", items[0].raw_text)
        finally:
            await client.aclose()

    async def test_reddit_hn_and_github_detail_read_timeouts_degrade_per_item(self) -> None:
        now_ms = 1_796_558_400_000
        old_utc = (now_ms - 90 * 60_000) / 1000.0

        def reddit_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/hot.json"):
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "id": "rt900",
                                        "title": "Thread with timing-out comments",
                                        "author": "alice",
                                        "created_utc": old_utc,
                                        "score": 85,
                                        "num_comments": 24,
                                        "selftext": "Detailed OP body covering the full argument with enough context for extraction. " * 2,
                                    }
                                }
                            ]
                        }
                    },
                )
            raise httpx.ReadTimeout("comment endpoint timed out")

        client = httpx.AsyncClient(transport=httpx.MockTransport(reddit_handler), follow_redirects=False)
        reddit = RedditHnCollector(client=client, pace_sec=0.0)
        try:
            items = await reddit.collect(
                SourceConfig(source_id="reddit_timeout", source_type="reddit", subreddit="test"),
                now_ms=now_ms,
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].external_id, "rt900")
        finally:
            await client.aclose()

        def hn_handler(request: httpx.Request) -> httpx.Response:
            if "search" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "hits": [
                            {
                                "objectID": "999002",
                                "title": "Story with timing-out thread",
                                "url": "https://example.org/story",
                                "author": "carol",
                                "points": 88,
                                "num_comments": 24,
                                "created_at_i": (now_ms - 90 * 60_000) // 1000,
                                "story_text": "<p>" + ("Detailed story body covering the full argument with enough context. " * 2) + "</p>",
                            }
                        ]
                    },
                )
            raise httpx.ReadTimeout("item endpoint timed out")

        client = httpx.AsyncClient(transport=httpx.MockTransport(hn_handler), follow_redirects=False)
        hn = RedditHnCollector(client=client, pace_sec=0.0)
        try:
            items = await hn.collect(SourceConfig(source_id="hn_timeout", source_type="hn"), now_ms=now_ms)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].external_id, "999002")
        finally:
            await client.aclose()

        def github_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/repositories":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "items": [
                            {
                                "id": 1002,
                                "full_name": "acme/timeout-agent",
                                "html_url": "https://github.com/acme/timeout-agent",
                                "description": "Local agent runtime with resilient collectors",
                                "stargazers_count": 910,
                                "forks_count": 12,
                                "language": "Python",
                                "topics": ["agents"],
                                "created_at": "2026-12-03T10:00:00Z",
                                "owner": {"login": "acme"},
                            }
                        ]
                    },
                )
            raise httpx.ReadTimeout("readme endpoint timed out")

        client = httpx.AsyncClient(transport=httpx.MockTransport(github_handler), follow_redirects=False)
        gh = GitHubRisingCollector(client=client)
        try:
            items = await gh.collect(
                SourceConfig(source_id="gh_timeout", source_type="github_rising", days_back=7, min_stars=100),
                now_ms=now_ms,
            )
            self.assertEqual(len(items), 1)
            self.assertIn("acme/timeout-agent", items[0].title)
            self.assertNotIn("[README EXCERPT]", items[0].raw_text)
        finally:
            await client.aclose()


class TestCollectorManagerCircuitBreaker(unittest.IsolatedAsyncioTestCase):
    async def test_circuit_breaker_cooldown_and_ops_notify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "mgr.db")
            await db.init()
            raw_repo = RawRepo(db)
            dedup = DedupService(raw_repo)
            alerts: list[tuple[str, str, str]] = []

            async def fake_notify(sev: str, title: str, body: str) -> None:
                alerts.append((sev, title, body))

            def handler(request: httpx.Request) -> httpx.Response:
                if "broken" in str(request.url):
                    return httpx.Response(503)
                atom = """<?xml version="1.0" encoding="utf-8"?>
                <feed xmlns="http://www.w3.org/2005/Atom">
                  <entry>
                    <id>ok-1</id>
                    <title>Healthy Source Item</title>
                    <link href="https://healthy.example.org/post-1"/>
                    <published>2026-12-06T10:00:00Z</published>
                    <summary>Detailed healthy feed item content exceeding minimum length requirements cleanly.</summary>
                  </entry>
                </feed>"""
                return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=atom)

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            rss = RssCollector(client=client)
            sources = [
                SourceConfig(source_id="src_broken", source_type="rss", url="https://broken.example.org/rss"),
                SourceConfig(source_id="src_healthy", source_type="rss", url="https://healthy.example.org/rss"),
            ]
            mgr = CollectorManager(
                sources=sources,
                raw_repo=raw_repo,
                ingest_fn=dedup.ingest_if_new,
                notify_fn=fake_notify,
                rss_collector=rss,
            )
            try:
                base_ms = 1_796_550_000_000
                for step in range(3):
                    res = await mgr.collect_all(now_ms=base_ms + step * 1000)
                    self.assertEqual(res["failed"], 1)

                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0][0], "WARN")
                health = await raw_repo.get_health("src_broken")
                assert health is not None
                self.assertEqual(health.consecutive_failures, 3)
                self.assertIsNotNone(health.cooldown_until_ms)

                # Next sweep within cooldown skips src_broken without incrementing failures
                res_cd = await mgr.collect_all(now_ms=base_ms + 60_000)
                self.assertEqual(res_cd["cooldown"], 1)
                self.assertEqual(res_cd["failed"], 0)
                self.assertEqual(compute_cooldown_ms(2, base_ms), None)
                self.assertEqual(compute_cooldown_ms(3, base_ms), base_ms + 3_600_000)
                self.assertEqual(compute_cooldown_ms(4, base_ms), base_ms + 7_200_000)
            finally:
                await mgr.close()
                await db.close()


class TestRedditOAuthAndGitHubRising(unittest.IsolatedAsyncioTestCase):
    async def test_reddit_oauth_client_credentials_flow(self) -> None:
        calls: list[tuple[str, str, str]] = []
        now_ms = 1_796_550_000_000
        old_utc = (now_ms - 90 * 60_000) / 1000.0

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, str(request.url), request.headers.get("Authorization", "")))
            if request.url.path == "/api/v1/access_token":
                return httpx.Response(200, json={"access_token": "tok_oauth_123", "expires_in": 3600})
            if request.url.host == "oauth.reddit.com" and request.url.path.endswith("/hot.json"):
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "id": "uk999",
                                        "title": "UK ISA allowance update discussion",
                                        "author": "uk_saver",
                                        "created_utc": old_utc,
                                        "score": 85,
                                        "num_comments": 24,
                                        "selftext": "Detailed breakdown of UK ISA and pension allowance changes for 2026-27 tax year " * 3,
                                    }
                                }
                            ]
                        }
                    },
                )
            if request.url.host == "oauth.reddit.com" and request.url.path.startswith("/comments/"):
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json=[{}, {"data": {"children": []}}],
                )
            return httpx.Response(404)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        collector = RedditHnCollector(
            client=client,
            reddit_client_id="cid_test",
            reddit_client_secret="csec_test",
            pace_sec=0.0,
        )
        try:
            src = SourceConfig(source_id="reddit_python", source_type="reddit", subreddit="Python", topic_hint="politics")
            items = await collector.collect(src, now_ms=now_ms)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].external_id, "uk999")
            self.assertEqual(calls[0][0], "POST")
            self.assertTrue(calls[1][1].startswith("https://oauth.reddit.com/r/Python/hot.json"))
            self.assertEqual(calls[1][2], "Bearer tok_oauth_123")
        finally:
            await client.aclose()

    async def test_github_rising_collector(self) -> None:
        auth_seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            auth_seen.append(request.headers.get("Authorization", ""))
            if request.url.path == "/search/repositories":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "items": [
                            {
                                "id": 1001,
                                "full_name": "acme/flash-agent",
                                "html_url": "https://github.com/acme/flash-agent",
                                "description": "Fast local AI workflow runner for Python 3.12",
                                "stargazers_count": 640,
                                "forks_count": 42,
                                "language": "Python",
                                "topics": ["ai", "agents", "python"],
                                "created_at": "2026-12-03T10:00:00Z",
                                "owner": {"login": "acme"},
                            }
                        ]
                    },
                )
            if request.url.path == "/repos/acme/flash-agent/readme":
                return httpx.Response(200, headers={"Content-Type": "text/plain"}, text="# Flash Agent\nZero-bloat local runner.")
            return httpx.Response(404)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        collector = GitHubRisingCollector(client=client, github_token="github_pat_test_123")
        try:
            src = SourceConfig(
                source_id="github_rising_python",
                source_type="github_rising",
                topic_hint="tech_ai",
                days_back=7,
                min_stars=100,
                language="Python",
            )
            items = await collector.collect(src, now_ms=1_796_550_000_000)
            self.assertEqual(len(items), 1)
            self.assertIn("acme/flash-agent", items[0].title)
            self.assertIn("[README EXCERPT]", items[0].raw_text)
            self.assertEqual(auth_seen[0], "Bearer github_pat_test_123")
        finally:
            await client.aclose()

    async def test_per_source_poll_interval_and_staggered_sweeps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "stagger.db")
            await db.init()
            raw_repo = RawRepo(db)
            dedup = DedupService(raw_repo)
            fetched: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                fetched.append(str(request.url))
                atom = f"""<?xml version="1.0" encoding="utf-8"?>
                <feed xmlns="http://www.w3.org/2005/Atom">
                  <entry>
                    <id>{request.url}-1</id>
                    <title>Item from {request.url}</title>
                    <link href="{request.url}/post-1"/>
                    <published>2026-12-06T10:00:00Z</published>
                    <summary>Detailed feed item content exceeding minimum length requirements cleanly.</summary>
                  </entry>
                </feed>"""
                return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=atom)

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            rss = RssCollector(client=client)
            sources = [
                SourceConfig(source_id="s1", source_type="rss", url="https://s1.example.org/rss", poll_interval_minutes=240),
                SourceConfig(source_id="s2", source_type="rss", url="https://s2.example.org/rss", poll_interval_minutes=240),
                SourceConfig(source_id="s3", source_type="rss", url="https://s3.example.org/rss", poll_interval_minutes=60),
            ]
            mgr = CollectorManager(
                sources=sources,
                raw_repo=raw_repo,
                ingest_fn=dedup.ingest_if_new,
                rss_collector=rss,
                max_sources_per_sweep=2,
            )
            try:
                t0 = 1_796_550_000_000
                r1 = await mgr.collect_all(now_ms=t0)
                self.assertEqual(r1["sources_checked"], 2)
                self.assertEqual(len(fetched), 2)

                # 5 min later: s3 runs (round-robin), s1 & s2 skipped (interval 240m not elapsed)
                r2 = await mgr.collect_all(now_ms=t0 + 5 * 60_000)
                self.assertEqual(r2["sources_checked"], 1)
                self.assertEqual(r2["skipped"], 2)
                self.assertEqual(len(fetched), 3)

                # 65 min later: s3 is due again (60m), s1 & s2 still skipped (240m)
                r3 = await mgr.collect_all(now_ms=t0 + 65 * 60_000)
                self.assertEqual(r3["sources_checked"], 1)
                self.assertEqual(r3["skipped"], 2)

                # 250 min later: s1 & s2 are due again (capped to 2 per sweep)
                r4 = await mgr.collect_all(now_ms=t0 + 250 * 60_000)
                self.assertEqual(r4["sources_checked"], 2)
            finally:
                await mgr.close()
                await client.aclose()
                await db.close()

    async def test_build_safe_http_client_public_transport_blocks_private_ip(self) -> None:
        from src.collectors.url_fetcher import build_safe_http_client

        client = build_safe_http_client(timeout_sec=5.0)
        try:
            self.assertIsInstance(client._transport, SafeAsyncHTTPTransport)
            self.assertIsInstance(client._transport.network_backend, SafeNetworkBackend)
            with self.assertRaises(SSRFError):
                await client.get("http://127.0.0.1/")
        finally:
            await client.aclose()
