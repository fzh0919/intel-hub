"""Which model endpoint to call: the main one, or the backup while the main one keeps failing (L4)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from src.config import EnvSettings
from src.pipeline.llm_compat import UpstreamCompat

_RETRY_MAIN_AFTER_SEC = 300.0


@dataclass(slots=True)
class Endpoint:
    """One OpenAI-compatible service with the models to use there."""

    name: str
    base_url: str
    api_key: str = field(repr=False)
    model: str
    synthesis_model: str = ""
    compat: UpstreamCompat = field(default_factory=UpstreamCompat, repr=False)

    @property
    def url(self) -> str:
        """The chat completions address."""
        return f"{self.base_url}/chat/completions"


def endpoints_from(settings: EnvSettings) -> list[Endpoint]:
    """Return the main endpoint and, when it is configured, the backup."""
    found = [Endpoint("主端点", settings.LLM_BASE_URL, settings.LLM_API_KEY, settings.LLM_MODEL, settings.LLM_SYNTHESIS_MODEL.strip())]
    if settings.LLM_FALLBACK_BASE_URL:
        found.append(Endpoint(
            "备用端点", settings.LLM_FALLBACK_BASE_URL, settings.LLM_FALLBACK_API_KEY, settings.LLM_FALLBACK_MODEL,
            settings.LLM_FALLBACK_SYNTHESIS_MODEL.strip()))
    return found


class EndpointRouter:
    """Moves calls to the backup after the main endpoint fails, and tries the main one again later."""

    def __init__(self, endpoints: list[Endpoint], *, mono_fn: Callable[[], float] = time.monotonic) -> None:
        self._main, self._backup = endpoints[0], endpoints[1] if len(endpoints) > 1 else None
        self._mono_fn = mono_fn
        self._down = False
        self._retry_main_at = 0.0

    def current(self) -> Endpoint:
        """Return the endpoint for the next call."""
        if self._backup is not None and self._down and self._mono_fn() < self._retry_main_at:
            return self._backup
        return self._main

    def is_trial(self, endpoint: Endpoint) -> bool:
        """True for a call that finds out whether the main endpoint is back; it deserves one attempt, not three."""
        return self._down and endpoint is self._main

    def succeeded(self, endpoint: Endpoint) -> str | None:
        """Record a finished call; returns a notice when the main endpoint has recovered."""
        if endpoint is not self._main or not self._down:
            return None
        self._down = False
        return "主模型端点已恢复，已切回。"

    def failed(self, endpoint: Endpoint, *, wait_sec: float = 0.0) -> tuple[bool, str | None]:
        """Record a call that failed for good.

        Returns whether the backup should take over this call, and a notice when that is a change.
        """
        if self._backup is None or endpoint is not self._main:
            return False, None
        first = not self._down
        self._down = True
        self._retry_main_at = self._mono_fn() + max(_RETRY_MAIN_AFTER_SEC, wait_sec)
        return True, f"主模型端点连续失败，已切换到备用端点（{self._backup.model}）。恢复后会自动切回。" if first else None
