"""YouTube channel RSS discovery + resilient pure-text transcript collector (L2)."""

from __future__ import annotations

import asyncio
import calendar
import logging
import random
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import feedparser
import httpx
from youtube_transcript_api import (
    AgeRestricted,
    InvalidVideoId,
    IpBlocked,
    NoTranscriptFound,
    PoTokenRequired,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeRequestFailed,
    YouTubeTranscriptApi,
)

from src.common.schemas import TOPIC_FALLBACK, VALID_TOPICS, CollectedItem, TopicType
from src.common.text_norm import truncate_head_mid_tail
from src.common.time_utils import now_utc_ms, parse_datetime_to_ms
from src.common.url_norm import hash_canonical_url
from src.config import SourceConfig
from src.collectors.base import (
    BaseCollector,
    CollectorRateLimitError,
    FetchError,
    MAX_COLLECTED_CHARS,
)
from src.collectors.url_fetcher import build_safe_http_client, safe_get_with_redirects

logger = logging.getLogger(__name__)

PREFERRED_LANGUAGES = ("en", "en-US", "en-GB", "zh-Hans", "zh-CN", "zh-Hant", "zh-TW", "zh")
DEFER_WINDOW_MS = 2 * 3_600_000
MAX_PERMANENT_SKIP_CACHE = 500
_NOISE_CUE_RE = re.compile(r"\[(?:music|applause|laughter|cheering)\]", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def _topic_or_default(topic: str) -> TopicType:
    return topic if topic in VALID_TOPICS else TOPIC_FALLBACK  # type: ignore[return-value]


def _extract_video_id(entry: Any) -> str | None:
    vid = str(entry.get("yt_videoid") or "").strip()
    if len(vid) == 11:
        return vid
    link = str(entry.get("link") or "").strip()
    if not link:
        return None
    parsed = urlsplit(link)
    if parsed.path == "/watch":
        v = (parse_qs(parsed.query).get("v") or [""])[0]
        return v if len(v) == 11 else None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"} and len(parts[1]) == 11:
        return parts[1]
    return None


def _entry_published_ms(entry: Any, fallback_ms: int) -> tuple[int, bool]:
    for key in ("published_parsed", "updated_parsed"):
        struct_val = entry.get(key)
        if struct_val is not None:
            try:
                return int(calendar.timegm(struct_val) * 1000), False
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Invalid YouTube feed timestamp %s: %s", key, exc)
    for key in ("published", "updated"):
        parsed = parse_datetime_to_ms(entry.get(key))
        if parsed is not None:
            return parsed, False
    return fallback_ms, True


def _format_mm_ss(seconds: float) -> str:
    total_sec = max(0, int(seconds))
    mins, secs = divmod(total_sec, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"[{hours:02d}:{mins:02d}:{secs:02d}]"
    return f"[{mins:02d}:{secs:02d}]"


def serialize_transcript(snippets: Any, *, title: str, author: str | None) -> str:
    """Merge timestamped transcript snippets into readable paragraphs with sparse markers."""
    paragraphs: list[str] = []
    current_parts: list[str] = []
    chars_since_marker = 0
    first_marker_done = False

    for snip in snippets:
        raw_text = snip.text if hasattr(snip, "text") else snip.get("text", "")
        start_sec = float(snip.start if hasattr(snip, "start") else snip.get("start", 0.0))
        cleaned = _WS_RE.sub(" ", _NOISE_CUE_RE.sub("", str(raw_text))).strip()
        if not cleaned:
            continue
        if not first_marker_done or chars_since_marker >= 2000:
            if current_parts:
                paragraphs.append(" ".join(current_parts))
                current_parts = []
            current_parts.append(f"{_format_mm_ss(start_sec)} {cleaned}")
            chars_since_marker = len(cleaned)
            first_marker_done = True
        else:
            current_parts.append(cleaned)
            chars_since_marker += len(cleaned) + 1

    if current_parts:
        paragraphs.append(" ".join(current_parts))

    header = f"[VIDEO | {author or 'YouTube'} | {title}]"
    body = "\n\n".join(paragraphs).strip()
    return f"{header}\n\n{body}".strip() if body else ""


class YouTubeCollector(BaseCollector):
    """YouTube channel RSS + caption collector with rate-limit & non-failure degradation."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        transcript_api_factory: Callable[[], Any] = YouTubeTranscriptApi,
        exists_fn: Callable[[str], Awaitable[bool]] | None = None,
        *,
        max_videos_per_tick: int = 3,
        caption_timeout_sec: float = 15.0,
        jitter_range: tuple[float, float] = (2.0, 5.0),
    ) -> None:
        self._owns_client = client is None
        self._client = client or build_safe_http_client()
        self._transcript_api_factory = transcript_api_factory
        self._exists_fn = exists_fn
        self._max_videos_per_tick = max_videos_per_tick
        self._caption_timeout_sec = caption_timeout_sec
        self._jitter_range = jitter_range
        self._etag_cache: dict[str, tuple[str | None, str | None]] = {}
        self._permanent_skip_ids: OrderedDict[str, None] = OrderedDict()

    def _remember_skip(self, video_id: str) -> None:
        self._permanent_skip_ids[video_id] = None
        self._permanent_skip_ids.move_to_end(video_id)
        while len(self._permanent_skip_ids) > MAX_PERMANENT_SKIP_CACHE:
            self._permanent_skip_ids.popitem(last=False)

    async def _fetch_feed_entries(self, source: SourceConfig) -> list[Any]:
        feed_url = source.url or (
            f"https://www.youtube.com/feeds/videos.xml?channel_id={source.channel_id}"
            if source.channel_id and source.channel_id != "UC..."
            else ""
        )
        if not feed_url:
            raise FetchError(f"YouTube source '{source.source_id}' missing valid channel_id/url", permanent=True)

        req_headers: dict[str, str] = {}
        etag, lm = self._etag_cache.get(source.source_id, (None, None))
        if etag:
            req_headers["If-None-Match"] = etag
        if lm:
            req_headers["If-Modified-Since"] = lm

        _, status, _, body, resp_headers = await safe_get_with_redirects(
            self._client, feed_url, headers=req_headers or None
        )
        new_etag = resp_headers.get("etag") or etag
        new_lm = resp_headers.get("last-modified") or lm
        if new_etag or new_lm:
            self._etag_cache[source.source_id] = (new_etag, new_lm)
        if status == 304:
            return []

        parsed = await asyncio.to_thread(feedparser.parse, body)
        return list(parsed.get("entries") or [])[: source.limit]

    async def _fetch_transcript(self, video_id: str) -> Any:
        api = self._transcript_api_factory()
        return await asyncio.wait_for(
            asyncio.to_thread(api.fetch, video_id, PREFERRED_LANGUAGES),
            timeout=self._caption_timeout_sec,
        )

    def _metadata_fallback(
        self,
        source: SourceConfig,
        entry: Any,
        video_url: str,
        title: str,
        author: str | None,
        pub_ms: int,
        pub_est: bool,
    ) -> CollectedItem | None:
        if not source.allow_metadata_fallback:
            return None
        desc = _WS_RE.sub(" ", str(entry.get("summary") or "")).strip()
        if len(desc) < 200:
            return None
        text = truncate_head_mid_tail(
            f"[VIDEO METADATA ONLY | {author or 'YouTube'} | {title}]\n\n{desc}",
            MAX_COLLECTED_CHARS,
        )
        return CollectedItem(
            source_type="youtube",
            source_id=source.source_id,
            external_id=str(entry.get("yt_videoid") or ""),
            url=video_url,
            title=title[:300],
            author=author,
            topic_hint=_topic_or_default(source.topic_hint),
            published_at_ms=pub_ms,
            published_at_estimated=pub_est,
            raw_text=text,
        )

    async def _collect_single_video(
        self,
        source: SourceConfig,
        entry: Any,
        video_id: str,
        ts_ms: int,
    ) -> tuple[CollectedItem | None, bool]:
        """Return (item, deferred) where deferred flags a fresh captionless retry candidate."""
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        pub_ms, pub_est = _entry_published_ms(entry, ts_ms)
        title = str(entry.get("title") or video_id).strip()[:300]
        author = str(entry.get("author") or "").strip()[:120] or None

        try:
            transcript = await self._fetch_transcript(video_id)
        except (IpBlocked, RequestBlocked, PoTokenRequired) as exc:
            raise CollectorRateLimitError(f"YouTube blocked transcript fetch: {exc}", status_code=429) from exc
        except (YouTubeRequestFailed, asyncio.TimeoutError) as exc:
            raise FetchError(f"YouTube transcript request failed for {video_id}: {exc}") from exc
        except NoTranscriptFound:
            if ts_ms - pub_ms < DEFER_WINDOW_MS:
                logger.info("Deferring fresh YouTube video %s (<2h) awaiting captions", video_id)
                return None, True
            self._remember_skip(video_id)
            return self._metadata_fallback(source, entry, video_url, title, author, pub_ms, pub_est), False
        except (TranscriptsDisabled, AgeRestricted, VideoUnavailable, VideoUnplayable, InvalidVideoId) as exc:
            logger.info("Skipping captionless/unavailable YouTube video %s: %s", video_id, type(exc).__name__)
            self._remember_skip(video_id)
            return self._metadata_fallback(source, entry, video_url, title, author, pub_ms, pub_est), False

        serialized = serialize_transcript(transcript, title=title, author=author)
        cleaned = truncate_head_mid_tail(serialized, MAX_COLLECTED_CHARS)
        if len(cleaned.strip()) < 50:
            return None, False

        return CollectedItem(
            source_type="youtube",
            source_id=source.source_id,
            external_id=video_id,
            url=video_url,
            title=title,
            author=author,
            topic_hint=_topic_or_default(source.topic_hint),
            published_at_ms=pub_ms,
            published_at_estimated=pub_est,
            raw_text=cleaned,
        ), False

    async def collect(
        self,
        source: SourceConfig,
        *,
        now_ms: int | None = None,
    ) -> list[CollectedItem]:
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        entries = await self._fetch_feed_entries(source)
        items: list[CollectedItem] = []
        fetched_count = 0
        deferred_or_truncated = False

        for entry in entries:
            if fetched_count >= self._max_videos_per_tick:
                deferred_or_truncated = True
                break
            video_id = _extract_video_id(entry)
            if not video_id or video_id in self._permanent_skip_ids:
                continue

            url_hash = hash_canonical_url(f"https://www.youtube.com/watch?v={video_id}")
            if self._exists_fn is not None and url_hash and await self._exists_fn(url_hash):
                continue

            if fetched_count > 0 and self._jitter_range[1] > 0:
                await asyncio.sleep(random.uniform(*self._jitter_range))
            fetched_count += 1

            item, deferred = await self._collect_single_video(source, entry, video_id, ts_ms)
            deferred_or_truncated = deferred_or_truncated or deferred
            if item is not None:
                items.append(item)
        if deferred_or_truncated:
            self._etag_cache.pop(source.source_id, None)
        return items

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
