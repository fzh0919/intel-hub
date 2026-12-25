"""L2 collector orchestrator with per-source circuit breaker and ordered shutdown."""

from __future__ import annotations

import asyncio
import copy
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from src.common.schemas import CollectedItem, SourceHealthRecord
from src.common.topics import TOPIC_FALLBACK, TopicType
from src.common.time_utils import now_utc_ms
from src.config import SourceConfig
from src.collectors.base import (
    CIRCUIT_BREAKER_THRESHOLD,
    BaseCollector,
    FetchError,
    compute_cooldown_ms,
)
from src.collectors.feed_cache import FeedCache, ValidatorStore
from src.collectors.feed_discovery import discover_source
from src.collectors.github_rising import GitHubRisingCollector
from src.collectors.reddit_hn import RedditHnCollector
from src.collectors.rss import RssCollector
from src.collectors.url_fetcher import ArticleExtractor, UrlFetcher, build_safe_http_client
from src.collectors.youtube import YouTubeCollector
from src.version import USER_AGENT

logger = logging.getLogger(__name__)

_MAX_PARALLEL_SOURCES = 6
_SOURCE_TIMEOUT_SEC = 120.0
_PREVIEW_TIMEOUT_SEC = 60.0
_PREVIEW_ID = "__preview__"

IngestCallback = Callable[[CollectedItem], Awaitable[tuple[str, int, str | None]]]
NotifyCallback = Callable[[str, str, str], Awaitable[None]]


@dataclass(slots=True)
class _Tally:
    """What happened to the items of one source."""

    created: int = 0
    duplicate: int = 0
    rejected: int = 0

    @property
    def stored(self) -> int:
        return self.created + self.duplicate


def _host_key(source: SourceConfig) -> str:
    """Sources with the same key are fetched one after another."""
    if source.source_type == "rss" and source.url:
        return (urlsplit(source.url).hostname or source.url).lower()
    return source.source_type


class RawHealthRepoProtocol(Protocol):
    """Minimal L1 RawRepo subset allowed for L2 health tracking and URL pre-checks."""

    async def find_duplicate(
        self,
        canonical_url_hash: str | None,
        source_id: str,
        external_id: str | None,
        content_hash: str | None,
    ) -> tuple[int, str] | None: ...

    async def get_health(self, source_id: str) -> SourceHealthRecord | None: ...

    async def record_source_attempt(
        self,
        source_id: str,
        source_type: str,
        attempt_ms: int,
        success: bool,
        items_added: int = 0,
        error_msg: str | None = None,
        cooldown_until_ms: int | None = None,
    ) -> SourceHealthRecord: ...


class CollectorManager:
    """Coordinates Golden Four collectors, circuit-breaker cooldowns, and cleanup."""

    def __init__(
        self,
        sources: list[SourceConfig],
        raw_repo: RawHealthRepoProtocol,
        ingest_fn: IngestCallback,
        *,
        notify_fn: NotifyCallback | None = None,
        reddit_user_agent: str = USER_AGENT,
        reddit_client_id: str = "",
        reddit_client_secret: str = "",
        github_token: str = "",
        default_poll_interval_minutes: int | None = None,
        max_sources_per_sweep: int = 0,
        source_timeout_sec: float = _SOURCE_TIMEOUT_SEC,
        validator_store: ValidatorStore | None = None,
        url_fetcher: UrlFetcher | None = None,
        article_extractor: ArticleExtractor = "auto",
        rss_collector: RssCollector | None = None,
        youtube_collector: YouTubeCollector | None = None,
        reddit_hn_collector: RedditHnCollector | None = None,
        github_rising_collector: GitHubRisingCollector | None = None,
    ) -> None:
        self._sources = list(sources)
        self._raw_repo = raw_repo
        self._ingest_fn = ingest_fn
        self._notify_fn = notify_fn
        self._default_poll_interval_minutes = default_poll_interval_minutes
        self._max_sources_per_sweep = max(0, int(max_sources_per_sweep))
        self._source_timeout_sec = source_timeout_sec
        feed_cache = FeedCache(validator_store)

        self.url_fetcher = url_fetcher or UrlFetcher(article_extractor=article_extractor)
        self.rss = rss_collector or RssCollector(
            url_fetcher=self.url_fetcher,
            exists_fn=self._url_hash_exists,
            feed_cache=feed_cache,
        )
        self.youtube = youtube_collector or YouTubeCollector(
            exists_fn=self._url_hash_exists, feed_cache=feed_cache)
        self.reddit_hn = reddit_hn_collector or RedditHnCollector(
            exists_fn=self._url_hash_exists,
            reddit_user_agent=reddit_user_agent,
            reddit_client_id=reddit_client_id,
            reddit_client_secret=reddit_client_secret,
        )
        self.github_rising = github_rising_collector or GitHubRisingCollector(
            exists_fn=self._url_hash_exists,
            github_token=github_token,
        )
        self._probe_client = build_safe_http_client(headers={"User-Agent": USER_AGENT})
        self._collectors: dict[str, BaseCollector] = {
            "rss": self.rss,
            "youtube": self.youtube,
            "reddit": self.reddit_hn,
            "hn": self.reddit_hn,
            "github_rising": self.github_rising,
        }

    def set_sources(self, sources: list[SourceConfig]) -> None:
        """Replace the sources; a sweep that is already running keeps the old ones."""
        self._sources = list(sources)

    async def discover(self, url: str) -> SourceConfig:
        """Describe the feed, channel or subreddit behind a link."""
        async with asyncio.timeout(_PREVIEW_TIMEOUT_SEC):
            return await discover_source(self._probe_client, url)

    async def preview(self, source: SourceConfig, *, limit: int = 3) -> list[CollectedItem]:
        """Fetch the latest items without storing them, including ones already in the archive."""
        probe = copy.copy(self._collectors[source.source_type])
        probe.exists_fn = None
        # A separate id keeps the source's saved ETag from answering "nothing new".
        trial = source.model_copy(
            update={"source_id": _PREVIEW_ID, "enabled": True, "limit": max(limit, min(source.limit, 10))})
        items: list[CollectedItem] = []
        async with asyncio.timeout(_PREVIEW_TIMEOUT_SEC):
            async with aclosing(probe.iter_items(trial, now_ms=now_utc_ms())) as fetched:
                async for item in fetched:
                    items.append(item)
                    if len(items) >= limit:
                        break
        return items

    async def _url_hash_exists(self, canonical_url_hash: str) -> bool:
        dup = await self._raw_repo.find_duplicate(canonical_url_hash, "__probe__", None, None)
        return dup is not None

    async def _notify_failure(self, source_id: str, failures: int, error_msg: str) -> None:
        if self._notify_fn is None or failures < CIRCUIT_BREAKER_THRESHOLD:
            return
        try:
            await self._notify_fn(
                "WARN",
                f"Collector circuit breaker: {source_id}",
                f"consecutive_failures={failures}; error={error_msg[:300]}",
            )
        except Exception as exc:
            logger.error("Failed to emit ops-notify alert for %s: %s", source_id, exc)

    def _is_interval_skipped(
        self,
        source: SourceConfig,
        health: SourceHealthRecord | None,
        ts_ms: int,
        respect_interval: bool,
    ) -> bool:
        if not respect_interval or not health or health.last_success_at_ms is None:
            return False
        interval_min = source.poll_interval_minutes
        if interval_min is None:
            interval_min = self._default_poll_interval_minutes
        return bool(interval_min and interval_min > 0 and (ts_ms - health.last_success_at_ms) < interval_min * 60_000)

    async def collect_source(
        self,
        source: SourceConfig,
        *,
        now_ms: int | None = None,
        respect_interval: bool = True,
    ) -> dict[str, Any]:
        """Collect one source, enforcing cooldowns, per-source intervals, and updating source_health."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        health = await self._raw_repo.get_health(source.source_id)
        if health and health.cooldown_until_ms and ts_ms < health.cooldown_until_ms:
            return {"source_id": source.source_id, "status": "cooldown", "created": 0, "duplicate": 0}
        if self._is_interval_skipped(source, health, ts_ms, respect_interval):
            return {"source_id": source.source_id, "status": "skipped", "created": 0, "duplicate": 0}

        collector = self._collectors.get(source.source_type)
        if collector is None:
            raise FetchError(f"No collector registered for {source.source_type}", permanent=True)
        return await self._collect_due_source(source, collector, health, ts_ms)

    async def _drain(self, collector: BaseCollector, source: SourceConfig, ts_ms: int, tally: _Tally) -> None:
        """Store items as they arrive; one bad item never costs the others."""
        async with aclosing(collector.iter_items(source, now_ms=ts_ms)) as items:
            async for item in items:
                try:
                    status, _, _ = await self._ingest_fn(item)
                except Exception as exc:
                    tally.rejected += 1
                    logger.warning("Could not store an item from %s: %s", source.source_id, exc)
                    continue
                if status == "created":
                    tally.created += 1
                else:
                    tally.duplicate += 1
        if tally.rejected == 0:
            await collector.commit(source)

    async def _collect_due_source(
        self, source: SourceConfig, collector: BaseCollector, health: SourceHealthRecord | None, ts_ms: int
    ) -> dict[str, Any]:
        tally = _Tally()
        error: Exception | None = None
        retry_after: int | None = None
        try:
            async with asyncio.timeout(self._source_timeout_sec):
                await self._drain(collector, source, ts_ms, tally)
        except TimeoutError:
            if tally.stored == 0:
                error = FetchError(f"No item within {self._source_timeout_sec:.0f}s")
            else:
                logger.info("%s ran out of time after %d item(s); the rest follows next sweep",
                            source.source_id, tally.stored)
        except Exception as exc:
            error = exc
            retry_after = exc.retry_after_sec if isinstance(exc, FetchError) else None
        if error is None and tally.rejected and tally.stored == 0:
            error = FetchError(f"None of {tally.rejected} item(s) could be stored")

        result = {"source_id": source.source_id, "created": tally.created, "duplicate": tally.duplicate}
        if error is None:
            await self._raw_repo.record_source_attempt(
                source.source_id, source.source_type, ts_ms, True, items_added=tally.created)
            return {**result, "status": "ok"}

        logger.warning("Collection failed for %s (%s): %s", source.source_id, source.source_type, error)
        failures = (health.consecutive_failures if health else 0) + 1
        await self._raw_repo.record_source_attempt(
            source.source_id,
            source.source_type,
            ts_ms,
            False,
            items_added=tally.created,
            error_msg=str(error)[:500] or type(error).__name__,
            cooldown_until_ms=compute_cooldown_ms(failures, ts_ms, retry_after_sec=retry_after),
        )
        await self._notify_failure(source.source_id, failures, str(error))
        return {**result, "status": "failed"}

    async def _due_sources(self, ts_ms: int, totals: dict[str, int]) -> list[SourceConfig]:
        """Return due sources, longest untouched first, and count the ones left out."""
        due: list[tuple[int, SourceConfig]] = []
        for source in self._sources:
            if not source.enabled:
                continue
            health = await self._raw_repo.get_health(source.source_id)
            if health and health.cooldown_until_ms and ts_ms < health.cooldown_until_ms:
                totals["cooldown"] += 1
                totals["sources_checked"] += 1
            elif self._is_interval_skipped(source, health, ts_ms, True):
                totals["skipped"] += 1
            else:
                due.append(((health.last_attempt_at_ms if health else None) or 0, source))
        due.sort(key=lambda pair: pair[0])
        selected = [source for _, source in due]
        return selected[: self._max_sources_per_sweep] if self._max_sources_per_sweep else selected

    async def collect_all(self, *, now_ms: int | None = None) -> dict[str, int]:
        """Collect every due source: several hosts at a time, but one request chain per host."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        totals = {"sources_checked": 0, "created": 0, "duplicate": 0, "failed": 0, "cooldown": 0, "skipped": 0}
        slots = asyncio.Semaphore(_MAX_PARALLEL_SOURCES)
        host_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

        async def _one(source: SourceConfig) -> None:
            async with host_locks[_host_key(source)], slots:
                res = await self.collect_source(source, now_ms=ts_ms)
            totals["sources_checked"] += 1
            totals["created"] += int(res["created"])
            totals["duplicate"] += int(res["duplicate"])
            if res["status"] == "failed":
                totals["failed"] += 1

        due = await self._due_sources(ts_ms, totals)
        async with asyncio.TaskGroup() as group:
            for source in due:
                group.create_task(_one(source), name=f"intel-hub-collect-{source.source_id}")
        return totals

    async def fetch_and_ingest_url(
        self,
        raw_url: str,
        *,
        topic_hint: TopicType = TOPIC_FALLBACK,
        source_id: str = "telegram_adhoc",
        now_ms: int | None = None,
    ) -> tuple[CollectedItem, tuple[str, int, str | None]]:
        """Fetch an ad-hoc URL safely and pass it through 0-token dedup."""
        item = await self.url_fetcher.fetch_url(
            raw_url,
            source_id=source_id,
            source_type="url",
            topic_hint=topic_hint,
            now_ms=now_ms,
        )
        ingest_result = await self._ingest_fn(item)
        return item, ingest_result

    async def close(self) -> None:
        """Close all owned HTTP clients."""
        for owner in (self.rss, self.youtube, self.reddit_hn, self.github_rising, self.url_fetcher):
            await owner.close()
        await self._probe_client.aclose()
