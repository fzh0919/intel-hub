"""Single place that synthesizes and delivers briefings for the scheduler and the bot (L5)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Literal

from src.bot.browse import story_buttons, weekly_buttons
from src.bot.replies import Buttons
from src.briefing_preview import PreviewDigestRepo, PreviewStoryRepo
from src.common.time_utils import ms_to_uk_date, ms_to_uk_dt, now_utc_ms, shift_uk_date, uk_local_ms
from src.config import EnvSettings, PipelineConfig
from src.ops_notifier import alert_brief_fallback
from src.pipeline.html_options import HtmlOptions
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.morning_digest import run_morning_brief
from src.pipeline.weekly_meta import run_weekly_meta
from src.storage.markdown_archive import MarkdownArchive

logger = logging.getLogger(__name__)

Edition = Literal["am", "pm"]
SYNTHESIS_TIMEOUT_SEC = 900.0  # hard cap for one briefing, including delivery
_DELIVERABLE = frozenset({"synthesized", "synthesized_pending_send", "empty"})
_PREVIEW_NOTE = (
    "<b>预览</b> · 不占用正式期，也不影响今天的定时简报。\n"
    "<i>预览里的条目编号不能用于 /ask，请等正式期。</i>"
)


class BriefingService:
    """Owns the briefing lock, pipeline parameters and Telegram delivery."""

    def __init__(
        self,
        *,
        llm_client: Any,
        intel_repo: Any,
        digest_repo: Any,
        markdown_archive: Any,
        telegram_client: Any,
        ops_notifier: Any,
        settings: EnvSettings,
        pipeline_config: PipelineConfig,
        digest_min_score: int = 6,
        story_repo: Any | None = None,
        web_search: Any | None = None,
        raw_repo: Any | None = None,
        state_repo: Any | None = None,
        excluded_source_ids: tuple[str, ...] = (),
        on_progress: Callable[[], None] | None = None,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._llm_client = llm_client
        self._intel_repo = intel_repo
        self._digest_repo = digest_repo
        self._markdown_archive = markdown_archive
        self._tg = telegram_client
        self._ops = ops_notifier
        self._settings = settings
        self._cfg = pipeline_config
        self._digest_min_score = int(digest_min_score)
        self._story_repo = story_repo
        self._web_search = web_search
        self._raw_repo = raw_repo
        self._state_repo = state_repo
        self._excluded_source_ids = tuple(excluded_source_ids)
        self._on_progress = on_progress
        self._now_ms_fn = now_ms_fn
        self._mono_fn = mono_fn
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        """True while a briefing is being written or delivered."""
        return self._lock.locked()

    # --- Public runs ------------------------------------------------------------------

    async def run_scheduled(
        self, edition: Edition, *, now_ms: int | None = None, uk_date: str | None = None
    ) -> dict[str, Any]:
        """Synthesize (or resume) the official issue and deliver it idempotently."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        deadline = self._mono_fn() + SYNTHESIS_TIMEOUT_SEC  # before the lock: waiting spends the budget
        async with self._lock:
            res = await self._synthesize(edition, ts_ms=ts_ms, uk_date=uk_date, deadline=deadline)
            await self._alert_degradation(edition, res)
            return await self._deliver(res)

    async def run_manual(self, edition: Edition, *, now_ms: int | None = None) -> dict[str, Any]:
        """Run on request: resume an undelivered issue, produce a due one, otherwise preview.

        A preview never becomes the official issue, so asking for one in the afternoon
        cannot swallow the evening briefing.
        """
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        pending = await self._digest_repo.get_latest_unsent_digest(f"-{edition}")
        if pending is not None:
            return await self.run_scheduled(edition, now_ms=ts_ms, uk_date=str(pending["uk_date"]))
        today = ms_to_uk_date(ts_ms)
        existing = await self._digest_repo.get_digest(f"{today}-{edition}")
        if existing is None and self.is_due(edition, ts_ms):
            return await self.run_scheduled(edition, now_ms=ts_ms, uk_date=today)
        return await self._run_preview(edition, ts_ms=ts_ms, uk_date=today)

    async def run_dry(self, edition: Edition | Literal["weekly"]) -> dict[str, Any]:
        """Write an issue without sending it, storing it or claiming its material."""
        ts_ms = self._now_ms_fn()
        if edition != "weekly":
            return await self._run_preview(edition, ts_ms=ts_ms, uk_date=ms_to_uk_date(ts_ms), deliver=False)
        async with self._lock:
            return await self._write_weekly(
                ts_ms, None, digest_repo=PreviewDigestRepo(self._digest_repo, ""), markdown_archive=self._preview_archive())

    async def run_weekly(self, *, now_ms: int | None = None, week_key: str | None = None) -> dict[str, Any]:
        """Run the weekly review and deliver it."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        async with self._lock:
            res = await self._write_weekly(
                ts_ms, week_key, digest_repo=self._digest_repo, markdown_archive=self._markdown_archive)
            return await self._deliver_weekly(res)

    async def _write_weekly(
        self, ts_ms: int, week_key: str | None, *, digest_repo: Any, markdown_archive: Any
    ) -> dict[str, Any]:
        return await run_weekly_meta(
            llm_client=self._llm_client,
            intel_repo=self._intel_repo,
            digest_repo=digest_repo,
            markdown_archive=markdown_archive,
            story_repo=self._story_repo,
            week_key=week_key,
            min_score=self._digest_min_score,
            now_ms=ts_ms,
            options=await self._html_options(),
        )

    def _preview_archive(self) -> MarkdownArchive:
        return MarkdownArchive(self._settings.INTEL_ARCHIVE_DIR / "preview")

    def is_due(self, edition: Edition, ts_ms: int) -> bool:
        """True inside the window in which today's official issue may be produced."""
        uk_dt = ms_to_uk_dt(ts_ms)
        clock = (uk_dt.hour, uk_dt.minute)
        if edition == "pm":
            return clock >= (self._cfg.daily_digest_hour_uk, self._cfg.daily_digest_minute_uk)
        # Never blast a stale morning brief right next to the evening digest.
        start = (self._cfg.morning_brief_hour_uk, self._cfg.morning_brief_minute_uk)
        return clock >= start and uk_dt.hour < self._cfg.daily_digest_hour_uk

    def next_issue(self, ts_ms: int) -> tuple[Edition, int]:
        """Return the edition that is due next and its scheduled time."""
        cfg, today = self._cfg, ms_to_uk_date(ts_ms)
        slots: list[tuple[Edition, int]] = []
        for day in (today, shift_uk_date(today, 1)):
            if cfg.morning_brief_enabled:
                slots.append(("am", uk_local_ms(day, cfg.morning_brief_hour_uk, cfg.morning_brief_minute_uk)))
            slots.append(("pm", uk_local_ms(day, cfg.daily_digest_hour_uk, cfg.daily_digest_minute_uk)))
        return next(slot for slot in slots if slot[1] > ts_ms)

    # --- Synthesis --------------------------------------------------------------------

    async def _synthesize(
        self,
        edition: Edition,
        *,
        ts_ms: int,
        uk_date: str | None,
        deadline: float,
        **overrides: Any,
    ) -> dict[str, Any]:
        cfg = self._cfg
        common: dict[str, Any] = {
            "llm_client": self._llm_client,
            "intel_repo": self._intel_repo,
            "digest_repo": self._digest_repo,
            "story_repo": self._story_repo,
            "markdown_archive": self._markdown_archive,
            "web_search": self._web_search,
            "raw_repo": self._raw_repo,
            "digest_min_score": self._digest_min_score,
            "exclude_source_ids": self._excluded_source_ids,
            "uk_date": uk_date,
            "now_ms": ts_ms,
            "on_progress": self._on_progress,
            "options": await self._html_options(),
            "phase_deadline_mono": deadline,
            "state_repo": self._state_repo,
            "ranking": cfg.ranking if cfg.editor_desk == "on" else None,
            **overrides,
        }
        if edition == "am":
            return await run_morning_brief(
                **common,
                window_hours=cfg.morning_window_hours,
                tavily_budget=cfg.morning_tavily_budget,
                max_total_stories=cfg.morning_max_total_stories,
                source_soft_cap=cfg.morning_source_soft_cap,
            )
        return await run_daily_digest(
            **common,
            tavily_budget=cfg.evening_tavily_budget,
            min_per_topic=cfg.evening_stories_per_topic_min,
            max_per_topic=cfg.evening_stories_per_topic_max,
            max_total_stories=cfg.evening_max_total_stories,
            brief_max_per_topic=cfg.evening_brief_per_topic_max,
            deep_max_total=cfg.evening_deep_max_total,
            source_soft_cap=cfg.evening_source_soft_cap,
            concurrency=cfg.evening_concurrency,
            candidate_pool_per_topic=cfg.evening_candidate_pool_per_topic,
            candidate_max_age_hours=cfg.evening_candidate_max_age_hours,
        )

    async def _html_options(self) -> HtmlOptions:
        cfg, lookup = self._cfg, getattr(self._tg, "get_username", None)
        return HtmlOptions(
            enabled=cfg.html_briefing_enabled, embed_fonts=cfg.html_embed_fonts, bilingual=cfg.html_bilingual_enabled,
            images=cfg.html_evening_images_enabled, max_photos=cfg.html_evening_max_photos,
            fonts_dir=self._settings.INTEL_FONTS_DIR, bot_username=str(await lookup()) if lookup is not None else "")

    async def _run_preview(self, edition: Edition, *, ts_ms: int, uk_date: str, deliver: bool = True) -> dict[str, Any]:
        deadline = self._mono_fn() + SYNTHESIS_TIMEOUT_SEC
        async with self._lock:
            res = await self._synthesize(
                edition, ts_ms=ts_ms, uk_date=uk_date, deadline=deadline,
                digest_repo=PreviewDigestRepo(self._digest_repo, uk_date),
                story_repo=PreviewStoryRepo(self._story_repo) if self._story_repo is not None else None,
                markdown_archive=self._preview_archive(),
                state_repo=None,
            )
            res["preview"] = True
            if not deliver:
                return res
            res["telegram_sent"] = await self._send(
                date=f"preview-{res['uk_date']}",
                chunks=[_PREVIEW_NOTE, *(res.get("telegram_chunks") or [])],
                html_path=res.get("html_archive_path"),
            )
            return res

    async def _alert_degradation(self, edition: Edition, res: dict[str, Any]) -> None:
        if self._ops is None:
            return
        if edition == "pm":
            await alert_brief_fallback(self._ops, res)
            return
        run_key = res.get("uk_date")
        degraded = res.get("degraded_topics") or []
        if degraded:
            await self._ops.send(
                f"Morning brief {run_key} degraded topics: {', '.join(degraded)}",
                severity="WARN",
                alert_key=f"morning_degraded_{run_key}",
            )
        if res.get("planner_fallback"):
            await self._ops.send(
                f"Morning brief {run_key} planner fallback: deterministic plan used",
                severity="WARN",
                alert_key=f"morning_plan_fallback_{run_key}",
            )

    # --- Delivery ---------------------------------------------------------------------

    async def _send(
        self, *, date: str, chunks: list[str], html_path: str | None, start_at: int = 0,
        doc_already_sent: bool = False, on_chunk_sent: Any = None, on_doc_sent: Any = None,
        buttons: Buttons | None = None,
    ) -> bool:
        if self._tg is None:
            return True
        return await self._tg.deliver_digest(
            self._settings.TELEGRAM_CHAT_ID,
            chunks=chunks,
            start_at=start_at,
            on_chunk_sent=on_chunk_sent,
            html_path=html_path,
            doc_already_sent=doc_already_sent,
            doc_filename=f"intel-hub-{date}.html",
            doc_caption=f"Intel Hub · {date}",
            on_doc_sent=on_doc_sent,
            buttons=buttons,
        )

    async def _deliver(self, res: dict[str, Any]) -> dict[str, Any]:
        """Deliver chunks and the optional HTML document, then mark the issue SENT."""
        if res.get("status") not in _DELIVERABLE:
            return res
        date = str(res["uk_date"])
        chunks = res.get("telegram_chunks") or []
        html_path = res.get("html_archive_path")
        doc_already_sent = bool(res.get("telegram_doc_sent"))
        if not chunks and not html_path:
            logger.warning("Digest %s produced no Telegram chunks; marking SENT to avoid a tight retry loop", date)

        async def _progress(sent_count: int) -> None:
            await self._digest_repo.update_digest_progress(date, sent_count)

        async def _doc_sent() -> None:
            await self._digest_repo.mark_digest_doc_sent(date)

        res["telegram_sent"] = await self._send(
            date=date, chunks=chunks, html_path=html_path,
            start_at=min(int(res.get("sent_chunks") or 0), len(chunks)),
            doc_already_sent=doc_already_sent, on_chunk_sent=_progress, on_doc_sent=_doc_sent,
            buttons=story_buttons(await self._story_repo.list_stories_for_run(date)) if self._story_repo else None)
        if res["telegram_sent"]:
            await self._digest_repo.mark_digest_sent(
                date, self._now_ms_fn(), len(chunks),
                doc_sent=self._tg is not None and bool(html_path or doc_already_sent))
        elif self._ops is not None:
            await self._ops.send(
                f"Failed to deliver digest {date} (chunks or HTML document)",
                severity="WARN",
                alert_key=f"digest_tg_{date}",
            )
        return res

    async def _deliver_weekly(self, res: dict[str, Any]) -> dict[str, Any]:
        """Deliver a weekly review like a briefing: a retry continues where the last attempt stopped."""
        chunks = res.get("telegram_chunks") or []
        if res.get("status") not in {"synthesized", "empty"} or not chunks:
            return res
        week_key, repo = str(res["week_key"]), self._digest_repo

        async def _progress(sent_count: int) -> None:
            await repo.update_weekly_delivery(week_key, sent_chunks=sent_count)

        async def _doc_sent() -> None:
            await repo.update_weekly_delivery(week_key, doc_sent=True)

        res["telegram_sent"] = await self._send(
            date=week_key, chunks=chunks, html_path=res.get("html_archive_path"),
            start_at=min(int(res.get("sent_chunks") or 0), len(chunks)), doc_already_sent=bool(res.get("telegram_doc_sent")),
            on_chunk_sent=_progress, on_doc_sent=_doc_sent, buttons=weekly_buttons(res.get("review")))
        if res["telegram_sent"]:
            await repo.update_weekly_delivery(week_key, sent_chunks=len(chunks), sent_at_ms=self._now_ms_fn())
        elif self._ops is not None:
            await self._ops.send(
                f"Failed to send weekly review {week_key} to Telegram",
                severity="WARN",
                alert_key=f"weekly_tg_{week_key}",
            )
        return res
