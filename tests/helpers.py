"""Shared builders for wiring tests."""

from __future__ import annotations

import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from src.bot.commands import BotCommands
from src.briefing_service import BriefingService
from src.common.time_utils import now_utc_ms
from src.config import EnvSettings, PipelineConfig, SourceConfig
from src.healthcheck import write_heartbeat
from src.scheduler import Scheduler
from src.source_registry import SourceRegistry


def _touch_heartbeat(path: Path) -> None:
    write_heartbeat(path, time.time())


def make_scheduler(
    *,
    collector_manager: Any,
    llm_client: Any,
    intel_repo: Any,
    digest_repo: Any,
    markdown_archive: Any,
    db: Any,
    telegram_client: Any,
    ops_notifier: Any,
    settings: EnvSettings,
    pipeline_config: PipelineConfig,
    story_repo: Any = None,
    web_search: Any = None,
    now_ms_fn: Callable[[], int] = now_utc_ms,
    mono_fn: Callable[[], float] = time.monotonic,
    write_heartbeat_fn: Callable[[Path], None] = _touch_heartbeat,
) -> Scheduler:
    """Build a Scheduler together with the BriefingService it drives."""

    def _beat(_component: str = "briefing") -> None:
        write_heartbeat_fn(settings.INTEL_HEARTBEAT_PATH)

    briefings = BriefingService(
        llm_client=llm_client,
        intel_repo=intel_repo,
        digest_repo=digest_repo,
        markdown_archive=markdown_archive,
        telegram_client=telegram_client,
        ops_notifier=ops_notifier,
        settings=settings,
        pipeline_config=pipeline_config,
        story_repo=story_repo,
        web_search=web_search,
        on_progress=_beat,
        now_ms_fn=now_ms_fn,
        mono_fn=mono_fn,
    )
    return Scheduler(
        briefings=briefings,
        collector_manager=collector_manager,
        digest_repo=digest_repo,
        db=db,
        ops_notifier=ops_notifier,
        settings=settings,
        pipeline_config=pipeline_config,
        beat_fn=_beat,
        now_ms_fn=now_ms_fn,
        mono_fn=mono_fn,
    )


class MemoryState:
    """Key/value state without a database."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str) -> None:
        self.values[key] = value


def make_registry(*source_ids: str) -> SourceRegistry:
    """Build a registry of plain RSS sources."""
    sources = [SourceConfig(source_id=name, source_type="rss", url=f"https://example.com/{name}") for name in source_ids]
    return SourceRegistry(sources, MemoryState(), lambda _sources: None)


async def tick_all(scheduler: Scheduler, now_ms: int) -> None:
    """Run one pass of every loop in sequence."""
    await scheduler.run_collection_tick(now_ms)
    await scheduler.run_maintenance_tick(now_ms)
    await scheduler.run_briefing_tick(now_ms)


def make_commands(
    *,
    intel_repo: Any = None,
    markdown_archive: Any = None,
    digest_repo: Any = None,
    llm_client: Any = None,
    story_repo: Any = None,
    web_search: Any = None,
    ops_notifier: Any = None,
    telegram_client: Any = None,
    settings: Any = None,
    pipeline_config: PipelineConfig | None = None,
    now_ms_fn: Callable[[], int] = now_utc_ms,
    qa_web_mode: str = "always",
    **surfaces: Any,
) -> BotCommands:
    """Build BotCommands together with the BriefingService behind /digest run."""
    briefings = BriefingService(
        llm_client=llm_client,
        intel_repo=intel_repo,
        digest_repo=digest_repo,
        markdown_archive=markdown_archive,
        telegram_client=telegram_client,
        ops_notifier=ops_notifier,
        settings=settings or SimpleNamespace(
            TELEGRAM_CHAT_ID=42, INTEL_FONTS_DIR=None, INTEL_ARCHIVE_DIR=Path(tempfile.gettempdir()) / "intel-hub-tests"),
        pipeline_config=pipeline_config or PipelineConfig(),
        story_repo=story_repo,
        web_search=web_search,
        now_ms_fn=now_ms_fn,
    )
    return BotCommands(
        digest_repo=digest_repo,
        llm_client=llm_client,
        web_search=web_search,
        qa_web_mode=qa_web_mode,
        briefings=briefings,
        **surfaces,
    )
