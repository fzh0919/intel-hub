"""Find what to subscribe to behind a link: a feed, a YouTube channel or a subreddit (L2)."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import feedparser
import httpx
from bs4 import BeautifulSoup

from src.collectors.base import FetchError
from src.collectors.url_fetcher import safe_get_with_redirects
from src.config import SourceConfig

_CHANNEL_RE = re.compile(r"^/channel/(UC[\w-]{10,40})")
_SUBREDDIT_RE = re.compile(r"^/r/(\w{2,30})")
_FEED_TYPES = {"application/rss+xml", "application/atom+xml"}


def _source_id(kind: str, name: str) -> str:
    """Readable id that stays unique when two names look alike."""
    readable = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24]
    return f"my_{kind}_{readable}_{hashlib.sha256(name.encode()).hexdigest()[:4]}"


def _youtube(channel_id: str) -> SourceConfig:
    return SourceConfig(
        source_id=_source_id("yt", channel_id), source_type="youtube", channel_id=channel_id,
        allow_metadata_fallback=True)


def _from_address(url: str) -> SourceConfig | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.").removeprefix("old.")
    if host == "reddit.com" and (match := _SUBREDDIT_RE.match(parts.path)):
        name = match.group(1)
        return SourceConfig(source_id=_source_id("reddit", name), source_type="reddit", subreddit=name)
    if host == "youtube.com" and (match := _CHANNEL_RE.match(parts.path)):
        return _youtube(match.group(1))
    return None


def _rss(url: str) -> SourceConfig:
    parts = urlsplit(url)
    if (parts.hostname or "") in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        channel = parse_qs(parts.query).get("channel_id")
        if channel:
            return _youtube(channel[0])
    name = f"{(parts.hostname or '').removeprefix('www.')}{parts.path}"
    return SourceConfig(source_id=_source_id("rss", name), source_type="rss", url=url)


def _advertised_feed(page: bytes, base_url: str) -> str | None:
    soup = BeautifulSoup(page, "html.parser")
    links: list[Any] = soup.find_all("link", rel="alternate")
    feeds = [
        (str(link.get("title") or ""), urljoin(base_url, str(link["href"])))
        for link in links
        if str(link.get("type") or "").lower() in _FEED_TYPES and link.get("href")
    ]
    # Blogs often list a comments feed next to the articles.
    feeds.sort(key=lambda feed: "comment" in f"{feed[0]} {feed[1]}".lower())
    return feeds[0][1] if feeds else None


async def discover_source(client: httpx.AsyncClient, url: str) -> SourceConfig:
    """Describe the source behind a link; raises FetchError when the page offers no feed."""
    known = _from_address(url)
    if known is not None:
        return known
    final_url, _, _, body, _ = await safe_get_with_redirects(client, url)
    parsed = await asyncio.to_thread(feedparser.parse, body)
    if parsed.get("version") and parsed.get("entries"):
        return _rss(final_url)
    feed_url = await asyncio.to_thread(_advertised_feed, body, final_url)
    if feed_url is None:
        raise FetchError("这个网页没有提供订阅源", permanent=True)
    return _rss(feed_url)
