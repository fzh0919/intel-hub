"""Base collector contract, shared errors, and circuit-breaker backoff helpers (L2)."""

from __future__ import annotations

import calendar
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

from src.common.schemas import CollectedItem
from src.common.topics import ACTIVE_TOPICS, TOPIC_FALLBACK, TopicType
from src.common.time_utils import now_utc_ms, parse_datetime_to_ms
from src.config import SourceConfig

logger = logging.getLogger(__name__)

CIRCUIT_BREAKER_THRESHOLD = 3
MAX_COOLDOWN_HOURS = 24
MAX_COLLECTED_CHARS = 160_000
MAX_CLOCK_SKEW_MS = 10 * 60_000


class SSRFError(ValueError):
    """Raised when a URL targets a forbidden scheme, host, port, or non-global IP."""


class FetchError(RuntimeError):
    """Raised on HTTP, parsing, or transport failures during collection."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_sec: int | None = None,
        permanent: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_sec = retry_after_sec
        self.permanent = permanent


class CollectorRateLimitError(FetchError):
    """Raised when an upstream source throttles requests (429 / IpBlocked)."""


def parse_retry_after(header_value: str | None) -> int | None:
    """Parse numeric Retry-After header seconds, clamped to [0, 86400]."""
    if not header_value:
        return None
    stripped = header_value.strip()
    if stripped.isdigit():
        return min(int(stripped), 86_400)
    return None


def compute_cooldown_ms(
    consecutive_failures: int,
    now_ms: int,
    *,
    retry_after_sec: int | None = None,
) -> int | None:
    """Compute next cooldown_until_ms once failures reach threshold or Retry-After is set."""
    if retry_after_sec is not None and retry_after_sec > 0:
        return now_ms + min(retry_after_sec, 86_400) * 1000
    if consecutive_failures < CIRCUIT_BREAKER_THRESHOLD:
        return None
    hours = min(2 ** (consecutive_failures - CIRCUIT_BREAKER_THRESHOLD), MAX_COOLDOWN_HOURS)
    return now_ms + hours * 3_600_000


def topic_or_default(topic: str, default: TopicType = TOPIC_FALLBACK) -> TopicType:
    """Return a configured topic when it is a known one."""
    return topic if topic in ACTIVE_TOPICS else default  # type: ignore[return-value]


def settle_published_ms(published_ms: int | None, now_ms: int) -> tuple[int, bool]:
    """Return (time, estimated); a missing or future time is replaced by the current one."""
    if published_ms is None or published_ms > now_ms + MAX_CLOCK_SKEW_MS:
        return now_ms, True
    return published_ms, False


def entry_published_ms(entry: Any, now_ms: int) -> tuple[int, bool]:
    """Read the publication time of a feedparser entry."""
    for key in ("published_parsed", "updated_parsed"):
        struct_val = entry.get(key)
        if struct_val is not None:
            try:
                return settle_published_ms(int(calendar.timegm(struct_val) * 1000), now_ms)
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("Invalid feed struct_time %s: %s", key, exc)
    for key in ("published", "updated"):
        parsed = parse_datetime_to_ms(entry.get(key))
        if parsed is not None:
            return settle_published_ms(parsed, now_ms)
    return now_ms, True


class BaseCollector(ABC):
    """Abstract interface for L2 pure-text source collectors."""

    # Tells whether a URL hash is already stored, so that known items are not fetched again.
    exists_fn: Callable[[str], Awaitable[bool]] | None = None

    @abstractmethod
    def iter_items(self, source: SourceConfig, *, now_ms: int) -> AsyncGenerator[CollectedItem]:
        """Yield items one by one, so that each can be stored before the next is fetched."""

    async def commit(self, source: SourceConfig) -> None:
        """Called once every yielded item is stored; a collector may now skip unchanged content."""
        _ = source

    async def collect(self, source: SourceConfig, *, now_ms: int | None = None) -> list[CollectedItem]:
        """Collect everything at once, for callers that do not store items individually."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        items = [item async for item in self.iter_items(source, now_ms=ts_ms)]
        await self.commit(source)
        return items

    async def close(self) -> None:
        """Release owned HTTP clients or background resources."""
        return None
