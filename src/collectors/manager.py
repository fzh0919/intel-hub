"""L2 collector orchestrator with per-source circuit breaker and ordered shutdown."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx

from src.common.schemas import TOPIC_FALLBACK, CollectedItem, SourceHealthRecord, TopicType
from src.common.time_utils import now_utc_ms
from src.config import SourceConfig
from src.collectors.base import (
    CIRCUIT_BREAKER_THRESHOLD,
    BaseCollector,
    FetchError,
    SSRFError,
    compute_cooldown_ms,
)
from src.collectors.github_rising import GitHubRisingCollector
from src.collectors.reddit_hn import RedditHnCollector
from src.collectors.rss import RssCollector
from src.collectors.url_fetcher import UrlFetcher
from src.collectors.youtube import YouTubeCollector
from src.version import USER_AGENT

logger = logging.getLogger(__name__)

IngestCallback = Callable[[CollectedItem], Awaitable[tuple[str, int, str | None]]]
NotifyCallback = Callable[[str, str, str], Awaitable[None]]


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
        url_fetcher: UrlFetcher | None = None,
        rss_collector: RssCollector | None = None,
        youtube_collector: YouTubeCollector | None = None,
        reddit_hn_collector: RedditHnCollector | None = None,
        github_rising_collector: GitHubRisingCollector | None = None,
    ) -> None:
        self._sources = sources
        self._raw_repo = raw_repo
        self._ingest_fn = ingest_fn
        self._notify_fn = notify_fn
        self._default_poll_interval_minutes = default_poll_interval_minutes
        self._max_sources_per_sweep = max(0, int(max_sources_per_sweep))
        self._sweep_cursor = 0

        self.url_fetcher = url_fetcher or UrlFetcher()
        self.rss = rss_collector or RssCollector(
            url_fetcher=self.url_fetcher,
            exists_fn=self._url_hash_exists,
        )
        self.youtube = youtube_collector or YouTubeCollector(exists_fn=self._url_hash_exists)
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
        self._collectors: dict[str, BaseCollector] = {
            "rss": self.rss,
            "youtube": self.youtube,
            "reddit": self.reddit_hn,
            "hn": self.reddit_hn,
            "github_rising": self.github_rising,
        }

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

        try:
            items = await collector.collect(source, now_ms=ts_ms)
            created = 0
            duplicate = 0
            for item in items:
                status, _, _ = await self._ingest_fn(item)
                if status == "created":
                    created += 1
                else:
                    duplicate += 1
            await self._raw_repo.record_source_attempt(
                source.source_id,
                source.source_type,
                ts_ms,
                True,
                items_added=created,
            )
            return {"source_id": source.source_id, "status": "ok", "created": created, "duplicate": duplicate}
        except (FetchError, SSRFError, httpx.HTTPError, Exception) as exc:
            logger.warning("Collection failed for %s (%s): %s", source.source_id, source.source_type, exc)
            next_failures = (health.consecutive_failures if health else 0) + 1
            retry_after = exc.retry_after_sec if isinstance(exc, FetchError) else None
            cooldown_until = compute_cooldown_ms(next_failures, ts_ms, retry_after_sec=retry_after)
            await self._raw_repo.record_source_attempt(
                source.source_id,
                source.source_type,
                ts_ms,
                False,
                error_msg=str(exc)[:500],
                cooldown_until_ms=cooldown_until,
            )
            await self._notify_failure(source.source_id, next_failures, str(exc))
            return {"source_id": source.source_id, "status": "failed", "created": 0, "duplicate": 0}

    async def collect_all(self, *, now_ms: int | None = None) -> dict[str, int]:
        """Run one staggered collection sweep across enabled due sources."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        totals = {"sources_checked": 0, "created": 0, "duplicate": 0, "failed": 0, "cooldown": 0, "skipped": 0}
        enabled = [s for s in self._sources if s.enabled]
        if not enabled:
            return totals

        start = self._sweep_cursor % len(enabled)
        ordered = enabled[start:] + enabled[:start]
        attempted = 0
        inspected = 0
        for source in ordered:
            if self._max_sources_per_sweep > 0 and attempted >= self._max_sources_per_sweep:
                break
            inspected += 1
            res = await self.collect_source(source, now_ms=ts_ms)
            status = res["status"]
            if status == "skipped":
                totals["skipped"] += 1
                continue
            totals["sources_checked"] += 1
            totals["created"] += int(res["created"])
            totals["duplicate"] += int(res["duplicate"])
            if status == "failed":
                totals["failed"] += 1
                attempted += 1
            elif status == "cooldown":
                totals["cooldown"] += 1
            else:
                attempted += 1
        self._sweep_cursor = (start + inspected) % len(enabled)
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
