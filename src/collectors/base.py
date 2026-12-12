"""Base collector contract, shared errors, and circuit-breaker backoff helpers (L2)."""

from __future__ import annotations

from abc import ABC, abstractmethod

from src.common.schemas import CollectedItem
from src.config import SourceConfig

CIRCUIT_BREAKER_THRESHOLD = 3
MAX_COOLDOWN_HOURS = 24
MAX_COLLECTED_CHARS = 160_000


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


class BaseCollector(ABC):
    """Abstract interface for L2 pure-text source collectors."""

    @abstractmethod
    async def collect(
        self,
        source: SourceConfig,
        *,
        now_ms: int | None = None,
    ) -> list[CollectedItem]:
        """Collect pure-text items from the configured source."""

    async def close(self) -> None:
        """Release owned HTTP clients or background resources."""
        return None
