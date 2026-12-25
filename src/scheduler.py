"""Independent collection, briefing and maintenance loops in the configured time zone (L5)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from src.breaking_alerts import BreakingAlerts
from src.briefing_service import SYNTHESIS_TIMEOUT_SEC, BriefingService, Edition
from src.common.time_utils import (
    ms_to_uk_date,
    ms_to_uk_dt,
    ms_to_uk_week_key,
    now_utc_ms,
    shift_uk_date,
    uk_local_ms,
)
from src.config import EnvSettings, PipelineConfig
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_DELIVERY_BACKOFF_SEC: tuple[float, ...] = (300.0, 900.0, 1800.0)
_MAX_DELIVERY_FAILS = 8
_COLLECTION_PHASE_TIMEOUT_SEC = 900.0  # safety net only: each source has its own, much shorter limit
_MAINTENANCE_PHASE_TIMEOUT_SEC = 900.0
_HEARTBEAT_KEEPALIVE_SEC = 30.0
_WEEKLY_CATCH_UP_MS = 48 * 3_600_000
_WEEKLY_GIVE_UP_SEC = 7 * 86_400.0

COMPONENTS: tuple[str, ...] = ("collection", "briefing", "maintenance")
_EDITION_NAMES: dict[str, str] = {"am": "Morning brief", "pm": "Daily digest"}
_GIVE_UP_KEYS: dict[str, str] = {"am": "morning", "pm": "digest"}


class Scheduler:
    """Runs three loops that cannot delay each other, each with its own liveness beat."""

    def __init__(
        self,
        *,
        briefings: BriefingService,
        collector_manager: Any,
        digest_repo: Any,
        db: Any,
        ops_notifier: Any,
        settings: EnvSettings,
        pipeline_config: PipelineConfig,
        beat_fn: Callable[[str], None],
        now_ms_fn: Callable[[], int] = now_utc_ms,
        mono_fn: Callable[[], float] = time.monotonic,
        tick_seconds: float = 30.0,
        alerts: BreakingAlerts | None = None,
    ) -> None:
        self._briefings = briefings
        self._collector_manager = collector_manager
        self._digest_repo = digest_repo
        self._db = db
        self._ops = ops_notifier
        self._settings = settings
        self._cfg = pipeline_config
        self._beat = beat_fn
        self._now_ms_fn = now_ms_fn
        self._mono_fn = mono_fn
        self._alerts = alerts
        self._tick_seconds = max(0.01, float(tick_seconds))
        self._secrets = settings.secret_values()

        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._last_collection_mono: float | None = None
        self._last_maint_date: str | None = None
        self._retry: dict[str, tuple[str, float, int]] = {}

    # --- Lifecycle --------------------------------------------------------------------

    def start(self) -> None:
        """Start the three loops; calling it again while they run does nothing."""
        if any(not task.done() for task in self._tasks):
            return
        self._stop_event.clear()
        ticks = {
            "collection": self.run_collection_tick,
            "briefing": self.run_briefing_tick,
            "maintenance": self.run_maintenance_tick,
        }
        self._tasks = [
            asyncio.create_task(self._loop(name, tick), name=f"intel-hub-{name}")
            for name, tick in ticks.items()
        ]

    async def close(self) -> None:
        """Let the loops finish briefly, then cancel whatever is still running."""
        self._stop_event.set()
        if not self._tasks:
            return
        _, pending = await asyncio.wait(self._tasks, timeout=5.0)
        for task in pending:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if pending:
            logger.info("Cancelled %d scheduler loop(s) on shutdown", len(pending))
        self._tasks = []

    async def _loop(self, name: str, tick: Callable[[], Awaitable[None]]) -> None:
        while not self._stop_event.is_set():
            self._beat(name)
            try:
                await tick()
            except Exception as exc:
                safe_err = redact_text(str(exc) or type(exc).__name__, self._secrets)
                logger.exception("Scheduler loop '%s' error: %s", name, safe_err)
                if self._ops is not None:
                    await self._ops.send(
                        f"Scheduler error ({name}): {safe_err[:300]}",
                        severity="WARN",
                        alert_key=f"scheduler_tick_error_{name}",
                    )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_seconds)
            except asyncio.TimeoutError:
                continue

    async def _run_phase(self, component: str, awaitable: Awaitable[Any], timeout: float) -> Any:
        """Run one job under a hard timeout while keeping its component's heartbeat fresh."""
        self._beat(component)

        async def _keepalive() -> None:
            while True:
                await asyncio.sleep(_HEARTBEAT_KEEPALIVE_SEC)
                self._beat(component)

        keepalive = asyncio.create_task(_keepalive(), name=f"intel-hub-heartbeat-{component}")
        try:
            return await asyncio.wait_for(awaitable, timeout=timeout)
        except asyncio.TimeoutError:
            logger.error("Scheduler job in '%s' exceeded its %.2fs limit", component, timeout)
            raise
        finally:
            keepalive.cancel()
            await asyncio.gather(keepalive, return_exceptions=True)
            self._beat(component)

    # --- Ticks ------------------------------------------------------------------------

    async def run_collection_tick(self, now_ms: int | None = None) -> None:
        """Run one collection sweep when it is due."""
        sweep_min = self._cfg.collection_sweep_interval_minutes or self._cfg.collection_interval_minutes
        last = self._last_collection_mono
        if last is not None and self._mono_fn() - last < sweep_min * 60:
            return
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        try:
            await self._run_phase(
                "collection", self._collector_manager.collect_all(now_ms=ts_ms), _COLLECTION_PHASE_TIMEOUT_SEC)
        finally:
            # A failed sweep waits its turn too: retrying at once would only hammer the same sources.
            self._last_collection_mono = self._mono_fn()

    async def run_maintenance_tick(self, now_ms: int | None = None) -> None:
        """Run daily maintenance once per local day after the configured time."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        uk_dt, uk_date = ms_to_uk_dt(ts_ms), ms_to_uk_date(ts_ms)
        if self._last_maint_date == uk_date:
            return
        if (uk_dt.hour, uk_dt.minute) < (self._cfg.prune_hour_uk, self._cfg.prune_minute_uk):
            return
        self._last_maint_date = uk_date
        # A failed backup must be reported, but pruning still has to happen.
        try:
            await self._run_phase("maintenance", self._db.backup(uk_date), _MAINTENANCE_PHASE_TIMEOUT_SEC)
        finally:
            await self._run_phase(
                "maintenance",
                self._db.maintenance(retention_days=self._settings.RAW_TEXT_RETENTION_DAYS),
                _MAINTENANCE_PHASE_TIMEOUT_SEC,
            )

    async def run_briefing_tick(self, now_ms: int | None = None) -> None:
        """Produce whichever briefing is due; one failing job never blocks the next."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        errors: list[Exception] = []
        jobs: list[Callable[[int], Awaitable[Any]]] = [self._morning_job, self._evening_job, self._weekly_job]
        if self._alerts is not None:
            jobs.append(self._alerts.run)
        for job in jobs:
            try:
                await self._run_phase("briefing", job(ts_ms), SYNTHESIS_TIMEOUT_SEC)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    # --- Retry state ------------------------------------------------------------------

    def _in_backoff(self, job: str, key: str) -> bool:
        state = self._retry.get(job)
        return state is not None and state[0] == key and self._mono_fn() < state[1]

    def _record_failure(self, job: str, key: str) -> int:
        """Schedule the next attempt and return how often this key has failed in a row."""
        state = self._retry.get(job)
        fails = state[2] + 1 if state is not None and state[0] == key else 1
        delay = _DELIVERY_BACKOFF_SEC[min(fails, len(_DELIVERY_BACKOFF_SEC)) - 1]
        self._retry[job] = (key, self._mono_fn() + delay, fails)
        return fails

    async def _give_up(self, message: str, alert_key: str) -> None:
        if self._ops is not None:
            await self._ops.send(message, severity="CRITICAL", alert_key=alert_key)

    # --- Briefings --------------------------------------------------------------------

    async def _morning_job(self, ts_ms: int) -> None:
        pending = await self._digest_repo.get_latest_unsent_digest("-am")
        if pending is not None:
            await self._run_edition("am", ts_ms, str(pending["uk_date"]))
        elif self._cfg.morning_brief_enabled and self._briefings.is_due("am", ts_ms):
            await self._run_new_edition("am", ts_ms, ms_to_uk_date(ts_ms))

    async def _evening_job(self, ts_ms: int) -> None:
        pending = await self._digest_repo.get_latest_unsent_digest("-pm")
        if pending is not None:
            await self._run_edition("pm", ts_ms, str(pending["uk_date"]))
            return
        today = ms_to_uk_date(ts_ms)
        if self._briefings.is_due("pm", ts_ms):
            await self._run_new_edition("pm", ts_ms, today)
        elif await self._missed_last_evening(today, ts_ms):
            await self._run_new_edition("pm", ts_ms, shift_uk_date(today, -1))

    async def _missed_last_evening(self, today: str, ts_ms: int) -> bool:
        """True when the service was down last evening and the morning brief is not due yet."""
        cfg = self._cfg
        if ts_ms >= uk_local_ms(today, cfg.morning_brief_hour_uk, cfg.morning_brief_minute_uk):
            return False
        yesterday = shift_uk_date(today, -1)
        if await self._digest_repo.get_digest(yesterday) is not None:  # pre-0.2.0 key
            return False
        due_ms = uk_local_ms(yesterday, cfg.daily_digest_hour_uk, cfg.daily_digest_minute_uk)
        return await self._digest_repo.has_digest_before(due_ms)

    async def _run_new_edition(self, edition: Edition, ts_ms: int, target_date: str) -> None:
        existing = await self._digest_repo.get_digest(f"{target_date}-{edition}")
        if existing and existing.get("status") in {"SENT", "FAILED"}:
            self._retry.pop(edition, None)
            return
        await self._run_edition(edition, ts_ms, target_date)

    async def _run_edition(self, edition: Edition, ts_ms: int, target: str) -> None:
        # Synthesis starts from a date and delivery resumes from a run key: count both as one issue.
        issue = target if target.endswith(f"-{edition}") or len(target) != 10 else f"{target}-{edition}"
        if self._in_backoff(edition, issue):
            return
        try:
            res = await self._briefings.run_scheduled(edition, now_ms=ts_ms, uk_date=target)
        except BaseException:
            self._record_failure(edition, issue)
            raise
        if res.get("telegram_sent") is not False and res.get("status") != "FAILED":
            self._retry.pop(edition, None)
            return
        if self._record_failure(edition, issue) >= _MAX_DELIVERY_FAILS:
            run_key = str(res.get("uk_date") or issue)
            await self._digest_repo.mark_digest_failed(run_key)
            self._retry.pop(edition, None)
            await self._give_up(
                f"{_EDITION_NAMES[edition]} {run_key} delivery failed {_MAX_DELIVERY_FAILS} times; marked FAILED",
                f"{_GIVE_UP_KEYS[edition]}_giveup_{run_key}",
            )

    async def _weekly_due_ms(self, ts_ms: int) -> int | None:
        """Return the scheduled time of the review that is due now or was missed recently."""
        cfg, uk_dt, today = self._cfg, ms_to_uk_dt(ts_ms), ms_to_uk_date(ts_ms)
        days_back = (uk_dt.weekday() - cfg.weekly_review_weekday_uk) % 7
        due_ms = uk_local_ms(shift_uk_date(today, -days_back), cfg.weekly_review_hour_uk, cfg.weekly_review_minute_uk)
        if days_back == 0:
            return due_ms if ts_ms >= due_ms else None
        if ts_ms - due_ms > _WEEKLY_CATCH_UP_MS or not await self._digest_repo.has_digest_before(due_ms):
            return None
        return due_ms

    async def _weekly_job(self, ts_ms: int) -> None:
        pending = await self._digest_repo.get_latest_unsent_weekly()
        if pending is not None:
            week_key, ref_ms = str(pending["week_key"]), ts_ms
        else:
            due_ms = await self._weekly_due_ms(ts_ms)
            if due_ms is None:
                return
            week_key, ref_ms = ms_to_uk_week_key(due_ms), due_ms
        if self._in_backoff("weekly", week_key):
            return
        existing = await self._digest_repo.get_weekly_review(week_key)
        if existing and existing.get("telegram_sent_at_ms"):
            self._retry.pop("weekly", None)
            return
        try:
            res = await self._briefings.run_weekly(now_ms=ref_ms, week_key=week_key)
        except BaseException:
            self._record_failure("weekly", week_key)
            raise
        if res.get("telegram_sent") is not False:
            self._retry.pop("weekly", None)
        elif self._record_failure("weekly", week_key) >= _MAX_DELIVERY_FAILS:
            self._retry["weekly"] = (week_key, self._mono_fn() + _WEEKLY_GIVE_UP_SEC, 0)
            await self._give_up(
                f"Weekly review {week_key} delivery failed {_MAX_DELIVERY_FAILS} times; pausing retries",
                f"weekly_giveup_{week_key}",
            )
