"""Continuous rate-limited background worker draining PENDING -> TRIAGED -> EXTRACTED (L4)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from src.common.time_utils import now_utc_ms
from src.common.schemas import IntelExtractionResult, NormalizedEntity, TriageResult
from src.config import PeakWindowConfig
from src.engine.event_linker import EventLinker
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError, RateLimiter
from src.pipeline.extractor import run_extraction
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.triage import run_triage, run_triage_batch
from src.redaction import redact_text
from src.version import PROMPT_VERSION

logger = logging.getLogger(__name__)

_BACKLOG_MAX_AGE_MS = 72 * 3_600_000
_EXPIRY_INTERVAL_MS = 3_600_000


def is_peak_utc(now_ms: int, peak_windows: Sequence[PeakWindowConfig]) -> bool:
    """Return True if now_ms falls inside any configured UTC peak window."""
    if not peak_windows:
        return False
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    is_weekday = dt.weekday() < 5
    for win in peak_windows:
        if win.weekdays_only and not is_weekday:
            continue
        if win.start_hour_utc <= dt.hour < win.end_hour_utc:
            return True
    return False


class BackgroundWorker:
    """Drains raw_items queue under 80% GENERAL budget while preserving crash-safe state."""

    def __init__(
        self,
        *,
        raw_repo: Any,
        intel_repo: Any,
        entity_normalizer: Any,
        llm_client: LLMClient,
        rate_limiter: RateLimiter,
        triage_min_score: int = 6,
        prompt_version: str = PROMPT_VERSION,
        model_name: str,
        poll_seconds: int = 15,
        peak_poll_seconds: int | None = None,
        peak_extract_batch: int = 2,
        peak_triage_batch: int = 4,
        peak_windows_utc: Sequence[PeakWindowConfig] = (),
        triage_request_size: int = 1,
        event_linker: EventLinker | None = None,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        secrets: tuple[str, ...] = (),
        on_ops_alert: Callable[[str, str], Awaitable[None]] | None = None,
        on_alive: Callable[[], None] | None = None,
    ) -> None:
        self._raw_repo = raw_repo
        self._intel_repo = intel_repo
        self._entity_normalizer = entity_normalizer
        self._llm_client = llm_client
        self._rate_limiter = rate_limiter
        self._triage_min_score = int(triage_min_score)
        self._prompt_version = prompt_version
        self._model_name = model_name
        self._poll_seconds = max(1, int(poll_seconds))
        self._peak_poll_seconds = max(1, int(peak_poll_seconds)) if peak_poll_seconds is not None else self._poll_seconds
        self._peak_extract_batch = max(1, int(peak_extract_batch))
        self._peak_triage_batch = max(1, int(peak_triage_batch))
        self._peak_windows_utc = tuple(peak_windows_utc)
        self._triage_request_size = max(1, int(triage_request_size))
        self._linker = event_linker
        self._now_ms_fn = now_ms_fn
        self._secrets = secrets
        self._on_ops_alert = on_ops_alert
        self._on_alive = on_alive or (lambda: None)
        self._last_expiry_ms = 0
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def current_pacing(self, now_ms: int | None = None) -> tuple[bool, int, int, int]:
        """Return (is_peak, poll_seconds, extract_batch, triage_batch) for current UTC time."""
        ts_ms = now_ms if now_ms is not None else self._now_ms_fn()
        if is_peak_utc(ts_ms, self._peak_windows_utc):
            return True, self._peak_poll_seconds, self._peak_extract_batch, self._peak_triage_batch
        return False, self._poll_seconds, 5, 10

    def start(self) -> None:
        """Start background worker loop if not already running."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="intel-hub-worker")

    async def close(self) -> None:
        """Signal loop stop and drain/cancel worker task cleanly."""
        self._stop_event.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=10.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.info("BackgroundWorker cancelled after drain timeout")
        except asyncio.CancelledError:
            logger.info("BackgroundWorker task cancelled")
        finally:
            self._task = None

    async def _handle_schema_failure(self, raw_id: int, exc: Exception) -> None:
        safe_err = redact_text(str(exc), self._secrets)[:300]
        new_status = await self._raw_repo.record_prompt_failure(raw_id, safe_err, max_retries=3)
        logger.warning("Schema failure for raw_id=%s -> status=%s: %s", raw_id, new_status, safe_err)
        if new_status == "FAILED" and self._on_ops_alert is not None:
            await self._on_ops_alert("WARN", f"raw_item {raw_id} hit FAILED ceiling: {safe_err[:120]}")

    async def _process_extract_batch(self, limit: int = 5) -> tuple[int, bool]:
        processed = 0
        triaged_rows = await self._raw_repo.fetch_triaged_for_extract(limit=limit)
        for row in triaged_rows:
            self._on_alive()
            if self._stop_event.is_set():
                return processed, True
            raw_id = int(row["id"])
            if await self._reuse_extraction(row):
                processed += 1
                continue
            try:
                extraction, entities, _ = await run_extraction(
                    self._llm_client,
                    self._entity_normalizer,
                    row,
                    triage_score=row.get("triage_score"),
                    triage_topic=row.get("triage_topic"),
                )
                now_ms = now_utc_ms()
                entry_id = await self._intel_repo.insert_extraction(
                    raw_item_id=raw_id,
                    extraction=extraction,
                    entities=entities,
                    model_name=getattr(self._llm_client, "last_extraction_model", "") or self._model_name,
                    prompt_version=self._prompt_version,
                    published_at_ms=int(row["published_at_ms"]),
                    extracted_at_ms=now_ms,
                    story_cluster_key=None,
                )
                await self._raw_repo.mark_extracted(raw_id)
                await self._link_event(entry_id, extraction, entities, row)
                processed += 1
            except (QuotaExceededError, RateLimitCooldownError, TransientLLMError) as exc:
                logger.info("Worker pausing extract on %s", exc)
                return processed, True
            except SchemaValidationError as exc:
                await self._handle_schema_failure(raw_id, exc)
        return processed, False

    async def _reuse_extraction(self, row: dict[str, Any]) -> bool:
        """Give a reprint the extraction of the original instead of paying for it again."""
        if self._linker is None:
            return False
        try:
            entry_id = await self._linker.reuse_extraction(row, prompt_version=self._prompt_version)
        except Exception as exc:  # the regular extraction still works
            logger.exception("Reprint check failed for raw_id=%s: %s", row["id"], type(exc).__name__)
            return False
        if entry_id is not None:
            logger.info("raw_id=%s is a reprint; reused as entry %s", row["id"], entry_id)
        return entry_id is not None

    async def _link_event(
        self, entry_id: int, extraction: IntelExtractionResult, entities: list[NormalizedEntity], row: dict[str, Any]
    ) -> None:
        if self._linker is None:
            return
        try:
            await self._linker.link_entry(
                entry_id, title=extraction.title_zh, topic=extraction.topic, entities=entities, row=row)
        except Exception as exc:  # an unlinked entry is still a complete entry
            logger.exception("Linking entry %s to an event failed: %s", entry_id, type(exc).__name__)

    async def _expire_backlog(self) -> None:
        now_ms = self._now_ms_fn()
        if now_ms - self._last_expiry_ms < _EXPIRY_INTERVAL_MS:
            return
        self._last_expiry_ms = now_ms
        expired = await self._raw_repo.expire_stale_pending(now_ms - _BACKLOG_MAX_AGE_MS)
        if expired:
            logger.warning("Dropped %d item(s) that waited more than 72h for triage", expired)

    async def _process_triage_batch(self, limit: int = 10) -> tuple[int, bool]:
        processed = 0
        pending_rows = await self._raw_repo.fetch_pending_for_triage(limit=limit)
        if len(pending_rows) >= limit:
            await self._expire_backlog()
        scored: dict[int, TriageResult] = {}
        for position, row in enumerate(pending_rows):
            self._on_alive()
            if self._stop_event.is_set():
                return processed, True
            raw_id = int(row["id"])
            try:
                if position % self._triage_request_size == 0:
                    scored = await self._score_together(
                        pending_rows[position : position + self._triage_request_size])
                res = scored.get(raw_id) or await run_triage(self._llm_client, row)
                keep = bool(res.keep and res.importance_score >= self._triage_min_score)
                await self._raw_repo.mark_triaged(
                    raw_id,
                    keep=keep,
                    score=res.importance_score,
                    topic=res.topic,
                    reason=res.reason,
                    triaged_at_ms=now_utc_ms(),
                    prompt_version=self._prompt_version,
                )
                processed += 1
            except (QuotaExceededError, RateLimitCooldownError, TransientLLMError) as exc:
                logger.info("Worker pausing triage on %s", exc)
                return processed, True
            except SchemaValidationError as exc:
                await self._handle_schema_failure(raw_id, exc)
        return processed, False

    async def _score_together(self, rows: list[dict[str, Any]]) -> dict[int, TriageResult]:
        return await run_triage_batch(self._llm_client, rows) if len(rows) > 1 else {}

    async def run_once(self) -> int:
        """Process one extract-first then triage pass using peak/off-peak pacing."""
        _, _, extract_limit, triage_limit = self.current_pacing()
        extracted, paused = await self._process_extract_batch(limit=extract_limit)
        if paused:
            return extracted
        triaged, _ = await self._process_triage_batch(limit=triage_limit)
        return extracted + triaged

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._on_alive()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_err = redact_text(str(exc), self._secrets)
                logger.exception("Unexpected BackgroundWorker loop error: %s", safe_err)
            _, sleep_seconds, _, _ = self.current_pacing()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(sleep_seconds))
            except asyncio.TimeoutError:
                continue
