"""Europe/London asyncio scheduler for hourly collection, digests, weekly meta, and maintenance (L5)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.common.time_utils import ms_to_uk_date, ms_to_uk_dt, ms_to_uk_week_key, now_utc_ms
from src.config import EnvSettings, PipelineConfig
from src.healthcheck import write_heartbeat
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.morning_digest import run_morning_brief
from src.pipeline.weekly_meta import run_weekly_meta
from src.ops_notifier import alert_brief_fallback
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_DELIVERY_BACKOFF_SEC: tuple[float, ...] = (300.0, 900.0, 1800.0)
_MAX_DELIVERY_FAILS = 8
_COLLECTION_PHASE_TIMEOUT_SEC = 150.0  # below the 180s Docker healthcheck threshold
_SYNTHESIS_PHASE_TIMEOUT_SEC = 900.0  # hard deadlock cap for briefings / digest / weekly meta
_HEARTBEAT_KEEPALIVE_SEC = 30.0  # refresh heartbeat well inside the 180s healthcheck window


class Scheduler:
    """Periodic UK-timezone orchestrator with heartbeat emission and clean shutdown."""

    def __init__(
        self,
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
        digest_min_score: int = 6,
        story_repo: Any | None = None,
        web_search: Any | None = None,
        raw_repo: Any | None = None,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        mono_fn: Callable[[], float] = time.monotonic,
        write_heartbeat_fn: Callable[[Path], None] = write_heartbeat,
        tick_seconds: float = 30.0,
        digest_lock: asyncio.Lock | None = None,
        digest_excluded_source_ids: tuple[str, ...] = (),
    ) -> None:
        self._collector_manager = collector_manager
        self._llm_client = llm_client
        self._intel_repo = intel_repo
        self._digest_repo = digest_repo
        self._markdown_archive = markdown_archive
        self._db = db
        self._tg = telegram_client
        self._ops = ops_notifier
        self._settings = settings
        self._cfg = pipeline_config
        self._digest_min_score = int(digest_min_score)
        self._story_repo = story_repo
        self._web_search = web_search
        self._raw_repo = raw_repo
        self._now_ms_fn = now_ms_fn
        self._mono_fn = mono_fn
        self._write_heartbeat = write_heartbeat_fn
        self._tick_seconds = max(1.0, float(tick_seconds))
        self._secrets = settings.secret_values()
        self._digest_lock = digest_lock or asyncio.Lock()
        self._digest_excluded_source_ids = tuple(digest_excluded_source_ids)

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_collection_mono: float = 0.0
        self._last_maint_date: str | None = None
        self._digest_retry: tuple[str, float, int] | None = None
        self._morning_retry: tuple[str, float, int] | None = None
        self._weekly_retry: tuple[str, float, int] | None = None

    @staticmethod
    def _is_in_backoff(state: tuple[str, float, int] | None, key: str, now_mono: float) -> bool:
        return state is not None and state[0] == key and now_mono < state[1]

    @staticmethod
    def _next_backoff(state: tuple[str, float, int] | None, key: str, now_mono: float) -> tuple[str, float, int]:
        fails = (state[2] + 1) if (state is not None and state[0] == key) else 1
        delay = _DELIVERY_BACKOFF_SEC[min(fails - 1, len(_DELIVERY_BACKOFF_SEC) - 1)]
        return (key, now_mono + delay, fails)

    def start(self) -> None:
        """Start scheduler background loop."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="intel-hub-scheduler")

    async def close(self) -> None:
        """Stop scheduler loop cleanly."""
        self._stop_event.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.info("Scheduler task cancelled on shutdown")
        except asyncio.CancelledError:
            logger.info("Scheduler task cancelled")
        finally:
            self._task = None

    async def run_hourly_collection(self, now_ms: int | None = None) -> dict[str, int]:
        """Run one full collection sweep across enabled sources."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        summary = await self._collector_manager.collect_all(now_ms=ts_ms)
        self._last_collection_mono = self._mono_fn()
        return summary

    async def _send_digest_payload(
        self, *, date: str, chunks: list[str], start_at: int, progress: Any,
        html_path: str | None, doc_already_sent: bool, doc_sent_cb: Any,
    ) -> bool:
        """Send chunks + optional HTML document, preferring the resumable helper."""
        deliver = getattr(self._tg, "deliver_digest", None)
        if deliver is None:  # legacy doubles without document support
            return await self._tg.send_chunks(
                self._settings.TELEGRAM_CHAT_ID,
                chunks,
                parse_mode="HTML",
                start_at=start_at,
                on_chunk_sent=progress,
            )
        return await deliver(
            self._settings.TELEGRAM_CHAT_ID,
            chunks=chunks,
            start_at=start_at,
            on_chunk_sent=progress,
            html_path=html_path,
            doc_already_sent=doc_already_sent,
            doc_filename=f"intel-hub-{date}.html",
            doc_caption=f"Intel Hub · {date}",
            on_doc_sent=doc_sent_cb,
        )

    async def _deliver_digest_result(self, res: dict[str, Any]) -> dict[str, Any]:
        """Deliver synthesized digest chunks + optional HTML document, then mark SENT."""
        chunks = res.get("telegram_chunks") or []
        if res.get("status") not in {"synthesized", "synthesized_pending_send", "empty"}:
            return res
        date = str(res["uk_date"])
        html_path = res.get("html_archive_path")
        doc_already_sent = bool(res.get("telegram_doc_sent"))
        if self._tg is not None and (chunks or html_path):
            async def _progress(sent_count: int) -> None:
                await self._digest_repo.update_digest_progress(date, sent_count)

            async def _doc_sent() -> None:
                await self._digest_repo.mark_digest_doc_sent(date)

            sent_ok = await self._send_digest_payload(
                date=date, chunks=chunks,
                start_at=min(int(res.get("sent_chunks") or 0), len(chunks)),
                progress=_progress, html_path=html_path,
                doc_already_sent=doc_already_sent, doc_sent_cb=_doc_sent)
            if sent_ok:
                if html_path or doc_already_sent:
                    await self._digest_repo.mark_digest_sent(
                        date, self._now_ms_fn(), len(chunks), doc_sent=True)
                else:
                    await self._digest_repo.mark_digest_sent(date, self._now_ms_fn(), len(chunks))
                res["telegram_sent"] = True
            else:
                res["telegram_sent"] = False
                res["telegram_doc_sent"] = 0
                if self._ops is not None:
                    await self._ops.send(
                        f"Failed to deliver digest {date} (chunks or HTML document)",
                        severity="WARN",
                        alert_key=f"digest_tg_{date}",
                    )
        elif self._tg is None:
            await self._digest_repo.mark_digest_sent(date, self._now_ms_fn(), len(chunks))
            res["telegram_sent"] = True
        else:
            logger.warning("Digest %s produced no Telegram chunks; marking SENT to avoid a tight retry loop", date)
            await self._digest_repo.mark_digest_sent(date, self._now_ms_fn(), 0)
            res["telegram_sent"] = True
        return res

    async def run_daily_digest_job(self, now_ms: int | None = None, uk_date: str | None = None) -> dict[str, Any]:
        """Synthesize the 20:00 UK Evening Deep Digest and deliver it idempotently."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        deadline = self._mono_fn() + _SYNTHESIS_PHASE_TIMEOUT_SEC  # before the lock: waiting spends phase budget
        async with self._digest_lock:
            res = await run_daily_digest(
                llm_client=self._llm_client,
                intel_repo=self._intel_repo,
                digest_repo=self._digest_repo,
                markdown_archive=self._markdown_archive,
                story_repo=self._story_repo,
                web_search=self._web_search,
                digest_min_score=self._digest_min_score,
                uk_date=uk_date,
                now_ms=ts_ms,
                tavily_budget=self._cfg.evening_tavily_budget,
                min_per_topic=self._cfg.evening_stories_per_topic_min,
                max_per_topic=self._cfg.evening_stories_per_topic_max,
                max_total_stories=self._cfg.evening_max_total_stories,
                brief_max_per_topic=self._cfg.evening_brief_per_topic_max,
                deep_max_total=self._cfg.evening_deep_max_total,
                source_soft_cap=self._cfg.evening_source_soft_cap,
                concurrency=self._cfg.evening_concurrency,
                candidate_pool_per_topic=self._cfg.evening_candidate_pool_per_topic,
                exclude_source_ids=self._digest_excluded_source_ids,
                on_progress=lambda: self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH),
                html_briefing_enabled=self._cfg.html_briefing_enabled,
                html_embed_fonts=self._cfg.html_embed_fonts,
                html_evening_images_enabled=self._cfg.html_evening_images_enabled,
                html_evening_max_photos=self._cfg.html_evening_max_photos,
                html_bilingual_enabled=self._cfg.html_bilingual_enabled, phase_deadline_mono=deadline,
                candidate_max_age_hours=self._cfg.evening_candidate_max_age_hours,
                fonts_dir=self._settings.INTEL_FONTS_DIR,
                raw_repo=self._raw_repo,
            )
            await alert_brief_fallback(self._ops, res)
            return await self._deliver_digest_result(res)

    async def run_morning_brief_job(self, now_ms: int | None = None, uk_date: str | None = None) -> dict[str, Any]:
        """Synthesize the 07:15 UK Morning Brief and deliver it idempotently."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        deadline = self._mono_fn() + _SYNTHESIS_PHASE_TIMEOUT_SEC  # before the lock: waiting spends phase budget
        async with self._digest_lock:
            res = await run_morning_brief(
                llm_client=self._llm_client,
                intel_repo=self._intel_repo,
                digest_repo=self._digest_repo,
                story_repo=self._story_repo,
                markdown_archive=self._markdown_archive,
                web_search=self._web_search,
                digest_min_score=self._digest_min_score,
                window_hours=self._cfg.morning_window_hours,
                tavily_budget=self._cfg.morning_tavily_budget,
                uk_date=uk_date,
                now_ms=ts_ms,
                exclude_source_ids=self._digest_excluded_source_ids,
                on_progress=lambda: self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH),
                html_briefing_enabled=self._cfg.html_briefing_enabled,
                html_embed_fonts=self._cfg.html_embed_fonts,
                html_bilingual_enabled=self._cfg.html_bilingual_enabled, phase_deadline_mono=deadline,
                max_total_stories=self._cfg.morning_max_total_stories,
                fonts_dir=self._settings.INTEL_FONTS_DIR,
                raw_repo=self._raw_repo,
            )
            degraded = res.get("degraded_topics") or []
            if degraded and self._ops is not None:
                await self._ops.send(
                    f"Morning brief {res.get('uk_date')} degraded topics: {', '.join(degraded)}",
                    severity="WARN",
                    alert_key=f"morning_degraded_{res.get('uk_date')}",
                )
            if res.get("planner_fallback") and self._ops is not None:
                await self._ops.send(
                    f"Morning brief {res.get('uk_date')} planner fallback: deterministic plan used",
                    severity="WARN",
                    alert_key=f"morning_plan_fallback_{res.get('uk_date')}",
                )
            return await self._deliver_digest_result(res)

    async def run_weekly_meta_job(self, now_ms: int | None = None, week_key: str | None = None) -> dict[str, Any]:
        """Run Sunday 21:30 UK weekly meta-review and deliver to Telegram if enabled."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        res = await run_weekly_meta(
            llm_client=self._llm_client,
            intel_repo=self._intel_repo,
            digest_repo=self._digest_repo,
            markdown_archive=self._markdown_archive,
            story_repo=self._story_repo,
            week_key=week_key,
            min_score=self._digest_min_score,
            now_ms=ts_ms,
        )
        chunks = res.get("telegram_chunks") or []
        if res.get("status") in {"synthesized", "empty"} and chunks:
            if self._tg is not None:
                sent_ok = await self._tg.send_chunks(self._settings.TELEGRAM_CHAT_ID, chunks, parse_mode="HTML")
                if sent_ok:
                    await self._digest_repo.save_weekly_review(
                        week_key=res["week_key"],
                        item_count=int(res.get("item_count") or 0),
                        review_markdown=str(res.get("review_markdown") or ""),
                        archive_path=str(res.get("archive_path") or ""),
                        sent_at_ms=self._now_ms_fn(),
                    )
                    res["telegram_sent"] = True
                else:
                    res["telegram_sent"] = False
                    if self._ops is not None:
                        await self._ops.send(
                            f"Failed to send weekly review {res['week_key']} to Telegram",
                            severity="WARN",
                            alert_key=f"weekly_tg_{res['week_key']}",
                        )
            else:
                await self._digest_repo.save_weekly_review(
                    week_key=res["week_key"],
                    item_count=int(res.get("item_count") or 0),
                    review_markdown=str(res.get("review_markdown") or ""),
                    archive_path=str(res.get("archive_path") or ""),
                    sent_at_ms=self._now_ms_fn(),
                )
                res["telegram_sent"] = True
        return res

    async def run_daily_maintenance_job(self, now_ms: int | None = None) -> dict[str, Any]:
        """Run 02:15 UK raw_text prune (per RAW_TEXT_RETENTION_DAYS) and WAL checkpoint."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        uk_date = ms_to_uk_date(ts_ms)
        stats = await self._db.maintenance(retention_days=self._settings.RAW_TEXT_RETENTION_DAYS)
        self._last_maint_date = uk_date
        return stats

    async def _maybe_run_morning_brief(self, uk_date: str, ts_ms: int, now_mono: float) -> None:
        pending = await self._digest_repo.get_latest_unsent_digest("-am")
        if pending is not None:
            target_date = str(pending["uk_date"])
            lookup_key = target_date
        else:
            if not self._cfg.morning_brief_enabled:
                return
            uk_dt = ms_to_uk_dt(ts_ms)
            # Window guard: never blast a stale brief right next to the evening digest.
            if (uk_dt.hour, uk_dt.minute) < (
                self._cfg.morning_brief_hour_uk, self._cfg.morning_brief_minute_uk
            ) or uk_dt.hour >= self._cfg.daily_digest_hour_uk:
                return
            target_date = uk_date
            lookup_key = f"{uk_date}-am"
        if self._is_in_backoff(self._morning_retry, target_date, now_mono):
            return
        existing = await self._digest_repo.get_digest(lookup_key)
        if existing and existing.get("status") in {"SENT", "FAILED"}:
            self._morning_retry = None
            return
        try:
            res = await self.run_morning_brief_job(now_ms=ts_ms, uk_date=target_date)
        except Exception:
            self._morning_retry = self._next_backoff(self._morning_retry, target_date, self._mono_fn())
            raise
        actual_key = str(res.get("uk_date") or lookup_key)
        if res.get("telegram_sent") is False or res.get("status") == "FAILED":
            self._morning_retry = self._next_backoff(self._morning_retry, actual_key, self._mono_fn())
            if self._morning_retry[2] >= _MAX_DELIVERY_FAILS:
                await self._digest_repo.mark_digest_failed(actual_key)
                self._morning_retry = None
                if self._ops is not None:
                    await self._ops.send(
                        f"Morning brief {actual_key} delivery failed {_MAX_DELIVERY_FAILS} times; marked FAILED",
                        severity="CRITICAL",
                        alert_key=f"morning_giveup_{actual_key}",
                    )
        else:
            self._morning_retry = None

    async def _maybe_run_daily_digest(self, uk_date: str, ts_ms: int, now_mono: float) -> None:
        pending = await self._digest_repo.get_latest_unsent_digest("-pm")
        if pending is not None:
            target_date = str(pending["uk_date"])
            lookup_key = target_date
        else:
            uk_dt = ms_to_uk_dt(ts_ms)
            if (uk_dt.hour, uk_dt.minute) < (self._cfg.daily_digest_hour_uk, self._cfg.daily_digest_minute_uk):
                return
            target_date = uk_date
            lookup_key = f"{uk_date}-pm"
        if self._is_in_backoff(self._digest_retry, target_date, now_mono):
            return
        existing_digest = await self._digest_repo.get_digest(lookup_key)
        if existing_digest and existing_digest.get("status") in {"SENT", "FAILED"}:
            self._digest_retry = None
            return
        try:
            res = await self.run_daily_digest_job(now_ms=ts_ms, uk_date=target_date)
        except Exception:
            self._digest_retry = self._next_backoff(self._digest_retry, target_date, self._mono_fn())
            raise
        actual_key = str(res.get("uk_date") or lookup_key)
        if res.get("telegram_sent") is False or res.get("status") == "FAILED":
            self._digest_retry = self._next_backoff(self._digest_retry, actual_key, self._mono_fn())
            if self._digest_retry[2] >= _MAX_DELIVERY_FAILS:
                await self._digest_repo.mark_digest_failed(actual_key)
                self._digest_retry = None
                if self._ops is not None:
                    await self._ops.send(
                        f"Daily digest {actual_key} delivery failed {_MAX_DELIVERY_FAILS} times; marked FAILED",
                        severity="CRITICAL",
                        alert_key=f"digest_giveup_{actual_key}",
                    )
        else:
            self._digest_retry = None

    async def _maybe_run_weekly_meta(self, week_key: str, ts_ms: int, now_mono: float) -> None:
        pending = await self._digest_repo.get_latest_unsent_weekly()
        if pending is not None:
            target_week = str(pending["week_key"])
        else:
            uk_dt = ms_to_uk_dt(ts_ms)
            if uk_dt.weekday() != self._cfg.weekly_review_weekday_uk:
                return
            if (uk_dt.hour, uk_dt.minute) < (self._cfg.weekly_review_hour_uk, self._cfg.weekly_review_minute_uk):
                return
            target_week = week_key
        if self._is_in_backoff(self._weekly_retry, target_week, now_mono):
            return
        existing_weekly = await self._digest_repo.get_weekly_review(target_week)
        if existing_weekly and existing_weekly.get("telegram_sent_at_ms"):
            self._weekly_retry = None
            return
        try:
            res = await self.run_weekly_meta_job(now_ms=ts_ms, week_key=target_week)
        except Exception:
            self._weekly_retry = self._next_backoff(self._weekly_retry, target_week, self._mono_fn())
            raise
        if res.get("telegram_sent") is False:
            self._weekly_retry = self._next_backoff(self._weekly_retry, target_week, self._mono_fn())
            if self._weekly_retry[2] >= _MAX_DELIVERY_FAILS:
                if self._ops is not None:
                    await self._ops.send(
                        f"Weekly review {target_week} delivery failed {_MAX_DELIVERY_FAILS} times; pausing retries",
                        severity="CRITICAL",
                        alert_key=f"weekly_giveup_{target_week}",
                    )
                self._weekly_retry = (target_week, self._mono_fn() + 7 * 86_400.0, 0)
        else:
            self._weekly_retry = None

    async def _run_phase(self, name: str, awaitable: Any, timeout: float | None) -> Any:
        """Run one scheduler phase with heartbeats on both boundaries and a hard timeout."""
        self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH)

        async def _keepalive() -> None:
            while True:
                await asyncio.sleep(_HEARTBEAT_KEEPALIVE_SEC)
                self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH)

        keepalive = asyncio.create_task(_keepalive(), name=f"intel-hub-heartbeat-{name}")
        try:
            if timeout is None:
                return await awaitable
            return await asyncio.wait_for(awaitable, timeout=timeout)
        except asyncio.TimeoutError:
            logger.error("Scheduler phase '%s' exceeded %.2fs hard timeout", name, timeout or 0.0)
            raise
        finally:
            keepalive.cancel()
            try:
                await keepalive
            except asyncio.CancelledError:
                pass
            self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH)

    async def run_tick(self, now_ms: int | None = None) -> None:
        """Evaluate heartbeat and UK-time scheduled jobs once."""
        self._write_heartbeat(self._settings.INTEL_HEARTBEAT_PATH)
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        uk_dt = ms_to_uk_dt(ts_ms)
        uk_date = ms_to_uk_date(ts_ms)
        now_mono = self._mono_fn()

        sweep_min = self._cfg.collection_sweep_interval_minutes or self._cfg.collection_interval_minutes
        interval_sec = float(sweep_min * 60)
        if self._last_collection_mono == 0.0 or (now_mono - self._last_collection_mono) >= interval_sec:
            await self._run_phase(
                "collection",
                self.run_hourly_collection(now_ms=ts_ms),
                _COLLECTION_PHASE_TIMEOUT_SEC,
            )

        if (uk_dt.hour, uk_dt.minute) >= (self._cfg.prune_hour_uk, self._cfg.prune_minute_uk):
            if self._last_maint_date != uk_date:
                await self._run_phase(
                    "maintenance",
                    self.run_daily_maintenance_job(now_ms=ts_ms),
                    None,
                )

        await self._run_phase(
            "morning_brief",
            self._maybe_run_morning_brief(uk_date, ts_ms, now_mono),
            _SYNTHESIS_PHASE_TIMEOUT_SEC,
        )
        await self._run_phase(
            "daily_digest",
            self._maybe_run_daily_digest(uk_date, ts_ms, now_mono),
            _SYNTHESIS_PHASE_TIMEOUT_SEC,
        )
        await self._run_phase(
            "weekly_meta",
            self._maybe_run_weekly_meta(ms_to_uk_week_key(ts_ms), ts_ms, now_mono),
            _SYNTHESIS_PHASE_TIMEOUT_SEC,
        )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_err = redact_text(str(exc), self._secrets)
                logger.exception("Scheduler tick error: %s", safe_err)
                if self._ops is not None:
                    await self._ops.send(
                        f"Scheduler error: {safe_err[:300]}",
                        severity="WARN",
                        alert_key="scheduler_tick_error",
                    )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_seconds)
            except asyncio.TimeoutError:
                continue
