"""RSS / Atom / Newsletter collector with conditional GET caching (L2)."""

from __future__ import annotations

import asyncio
import calendar
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import feedparser
import httpx

from src.common.schemas import TOPIC_FALLBACK, VALID_TOPICS, CollectedItem, TopicType
from src.common.text_norm import truncate_head_mid_tail
from src.common.time_utils import now_utc_ms, parse_datetime_to_ms
from src.common.url_norm import hash_canonical_url
from src.config import SourceConfig
from src.version import USER_AGENT
from src.collectors.base import BaseCollector, FetchError, MAX_COLLECTED_CHARS, SSRFError
from src.collectors.url_fetcher import (
    UrlFetcher,
    build_safe_http_client,
    html_to_clean_text,
    safe_get_with_redirects,
)

logger = logging.getLogger(__name__)
_RSS_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": USER_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}


def _topic_or_default(topic: str) -> TopicType:
    return topic if topic in VALID_TOPICS else TOPIC_FALLBACK  # type: ignore[return-value]


def _entry_published_ms(entry: Any, fallback_ms: int) -> tuple[int, bool]:
    for key in ("published_parsed", "updated_parsed"):
        struct_val = entry.get(key)
        if struct_val is not None:
            try:
                return int(calendar.timegm(struct_val) * 1000), False
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Invalid feed struct_time %s: %s", key, exc)
    for key in ("published", "updated"):
        parsed = parse_datetime_to_ms(entry.get(key))
        if parsed is not None:
            return parsed, False
    return fallback_ms, True


def _extract_entry_html(entry: Any) -> str:
    contents = entry.get("content")
    if isinstance(contents, list) and contents:
        first = contents[0]
        if isinstance(first, dict) and first.get("value"):
            return str(first["value"])
    for key in ("summary", "description"):
        val = entry.get(key)
        if val:
            return str(val)
    return ""


class RssCollector(BaseCollector):
    """Pure-text RSS/Atom/Newsletter collector using ETag/If-Modified-Since."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        url_fetcher: UrlFetcher | None = None,
        exists_fn: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or build_safe_http_client(headers=_RSS_DEFAULT_HEADERS)
        self._url_fetcher = url_fetcher
        self._exists_fn = exists_fn
        self._etag_cache: dict[str, tuple[str | None, str | None]] = {}

    async def _maybe_fetch_full(
        self,
        source: SourceConfig,
        link: str,
        summary_text: str,
        now_ms: int,
    ) -> str:
        if not (source.fetch_full_text and self._url_fetcher and link):
            return summary_text
        try:
            full_item = await self._url_fetcher.fetch_url(
                link,
                source_id=source.source_id,
                source_type="rss",
                topic_hint=_topic_or_default(source.topic_hint),
                now_ms=now_ms,
            )
            return full_item.raw_text if len(full_item.raw_text) > len(summary_text) else summary_text
        except (FetchError, SSRFError, httpx.HTTPError) as exc:
            logger.warning("RSS full-text fallback failed for %s (%s): %r", source.source_id, link, exc)
            return summary_text

    async def _build_entry_item(
        self,
        source: SourceConfig,
        entry: Any,
        ts_ms: int,
    ) -> CollectedItem | None:
        link = str(entry.get("link") or "").strip() or None
        ext_id = str(entry.get("id") or link or "").strip() or None
        if not link and not ext_id:
            return None

        if link and self._exists_fn is not None:
            url_hash = hash_canonical_url(link)
            if url_hash and await self._exists_fn(url_hash):
                return None

        pub_ms, pub_est = _entry_published_ms(entry, ts_ms)
        summary_text = html_to_clean_text(_extract_entry_html(entry))
        body_text = await self._maybe_fetch_full(source, link or "", summary_text, ts_ms)
        cleaned = truncate_head_mid_tail(body_text, MAX_COLLECTED_CHARS)
        if len(cleaned.strip()) < 50:
            return None

        title = str(entry.get("title") or "").strip() or cleaned.splitlines()[0][:120]
        author = str(entry.get("author") or "").strip()[:120] or None
        return CollectedItem(
            source_type="rss",
            source_id=source.source_id,
            external_id=ext_id[:256] if ext_id else None,
            url=link[:2048] if link else None,
            title=title[:300],
            author=author,
            topic_hint=_topic_or_default(source.topic_hint),
            published_at_ms=pub_ms,
            published_at_estimated=pub_est,
            raw_text=cleaned,
        )

    async def collect(
        self,
        source: SourceConfig,
        *,
        now_ms: int | None = None,
    ) -> list[CollectedItem]:
        if not source.url:
            raise FetchError(f"RSS source '{source.source_id}' missing url", permanent=True)

        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        req_headers: dict[str, str] = {}
        cached_etag, cached_lm = self._etag_cache.get(source.source_id, (None, None))
        if cached_etag:
            req_headers["If-None-Match"] = cached_etag
        if cached_lm:
            req_headers["If-Modified-Since"] = cached_lm

        _, status, _, body, resp_headers = await safe_get_with_redirects(
            self._client, source.url, headers=req_headers or None
        )
        new_etag = resp_headers.get("etag") or cached_etag
        new_lm = resp_headers.get("last-modified") or cached_lm
        if new_etag or new_lm:
            self._etag_cache[source.source_id] = (new_etag, new_lm)
        if status == 304:
            return []

        parsed = await asyncio.to_thread(feedparser.parse, body)
        entries = list(parsed.get("entries") or [])[: source.limit]
        items: list[CollectedItem] = []
        for entry in entries:
            item = await self._build_entry_item(source, entry, ts_ms)
            if item is not None:
                items.append(item)
        return items

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
