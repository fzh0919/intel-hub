"""Write-free stand-ins that let a briefing run without touching the official issue (L5).

A preview uses the real candidates and the real pipeline, but it neither claims entries,
nor stores a run or its stories, nor overwrites the official archive files.
"""

from __future__ import annotations

from typing import Any


class PreviewDigestRepo:
    """Reads through to the real repository; today's run is invisible and never written."""

    def __init__(self, inner: Any, target_date: str) -> None:
        self._inner = inner
        self._target_date = target_date

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        if uk_date is not None and uk_date.startswith(self._target_date):
            return None
        return await self._inner.get_digest(uk_date)

    async def commit_synthesized_digest(self, **_: Any) -> int:
        return 0

    async def get_weekly_review(self, _week_key: str) -> dict[str, Any] | None:
        return None

    async def save_weekly_review(self, **_: Any) -> None:
        return None


class PreviewStoryRepo:
    """Reads through to the real repository; stories are never written."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def replace_run_stories(self, *_: Any, **__: Any) -> int:
        return 0
