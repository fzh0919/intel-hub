"""Async RPM token bucket and UTC-aligned daily quota gate with 20% hard reservation (L3)."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from src.common.time_utils import ms_to_uk_date, ms_to_utc_date, now_utc_ms, utc_midnight_ms

_GENERAL_STAGES = frozenset({"triage", "extract_map", "extract_reduce", "extract"})
_RESERVED_STAGES = frozenset(
    {
        "morning_brief",
        "morning_plan",
        "editor_desk",
        "digest_select",
        "digest_dossier",
        "digest_brief",
        "digest",
        "weekly_meta",
        "qa",
        "photo_curate",
        "html_translate",
    }
)


class QuotaExceededError(RuntimeError):
    """Raised when a call cannot proceed under daily request/token reservation rules."""

    def __init__(self, pool: str, reason: str) -> None:
        super().__init__(f"{pool} quota exceeded: {reason}")
        self.pool = pool
        self.reason = reason


class RateLimitCooldownError(RuntimeError):
    """Raised when upstream 429 cooldown is active and caller should back off."""

    def __init__(self, cooldown_seconds: float) -> None:
        super().__init__(f"rate limiter in cooldown for {cooldown_seconds:.1f}s")
        self.cooldown_seconds = cooldown_seconds


class RateLimiter:
    """Priority token-bucket RPM limiter + UTC-midnight daily quota & 20% reserve gate."""

    def __init__(
        self,
        digest_repo: Any,
        max_rpm: int = 30,
        daily_request_budget: int = 2000,
        daily_token_budget: int = 5_000_000,
        reserved_ratio: float = 0.20,
        *,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        mono_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._digest_repo = digest_repo
        self._max_rpm = max(1, int(max_rpm))
        self._daily_req_budget = max(1, int(daily_request_budget))
        self._daily_tok_budget = max(1, int(daily_token_budget))
        self._reserved_ratio = float(reserved_ratio)
        self._now_ms_fn = now_ms_fn
        self._mono_fn = mono_fn
        self._sleep_fn = sleep_fn

        self._burst_cap = float(min(self._max_rpm, 5))
        self._refill_per_sec = self._max_rpm / 60.0
        self._tokens = self._burst_cap
        self._last_refill_mono = self._mono_fn()

        self._quota_lock = asyncio.Lock()
        self._rpm_lock = asyncio.Lock()
        self._leases: dict[str, tuple[str, int, int]] = {}
        self._reserved_waiters = 0
        self._cooldown_until_mono = 0.0

    def _general_limits(self) -> tuple[int, int]:
        ratio = max(0.0, min(0.95, 1.0 - self._reserved_ratio))
        return (
            math.floor(self._daily_req_budget * ratio),
            math.floor(self._daily_tok_budget * ratio),
        )

    def _qa_reserve_floor(self) -> tuple[int, int]:
        req_floor = min(50, max(2, math.floor(self._daily_req_budget * 0.05)))
        tok_floor = min(150_000, max(2_000, math.floor(self._daily_tok_budget * 0.05)))
        return req_floor, tok_floor

    def set_cooldown(self, seconds: float) -> None:
        """Activate upstream 429 cooldown window."""
        if seconds <= 0:
            return
        until = self._mono_fn() + float(seconds)
        if until > self._cooldown_until_mono:
            self._cooldown_until_mono = until

    def cooldown_remaining_sec(self) -> float:
        """Return remaining upstream cooldown seconds."""
        return max(0.0, self._cooldown_until_mono - self._mono_fn())

    def _in_flight_for_day(self, day_start_ms: int) -> tuple[int, int]:
        reqs = 0
        toks = 0
        for _, est_toks, lease_day_ms in self._leases.values():
            if lease_day_ms == day_start_ms:
                reqs += 1
                toks += est_toks
        return reqs, toks

    async def _read_utc_usage(self, day_start_ms: int) -> tuple[int, int]:
        usage = await self._digest_repo.get_usage_since(day_start_ms)
        db_reqs = int(usage.get("requests", usage.get("request_count", 0)) or 0)
        if "total_tokens" in usage:
            db_toks = int(usage["total_tokens"] or 0)
        else:
            db_toks = int(usage.get("prompt_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0)
        flight_reqs, flight_toks = self._in_flight_for_day(day_start_ms)
        return db_reqs + flight_reqs, db_toks + flight_toks

    def _check_budget(self, stage: str, est_tokens: int, reqs_used: int, toks_used: int) -> None:
        if stage in _GENERAL_STAGES:
            gen_req_lim, gen_tok_lim = self._general_limits()
            if reqs_used >= gen_req_lim:
                raise QuotaExceededError("general", f"requests {reqs_used}/{gen_req_lim}")
            if toks_used + est_tokens > gen_tok_lim:
                raise QuotaExceededError("general", f"tokens {toks_used + est_tokens}/{gen_tok_lim}")
            return

        if reqs_used >= self._daily_req_budget:
            raise QuotaExceededError("reserved", f"requests {reqs_used}/{self._daily_req_budget}")
        if toks_used + est_tokens > self._daily_tok_budget:
            raise QuotaExceededError("reserved", f"tokens {toks_used + est_tokens}/{self._daily_tok_budget}")

        if stage == "qa":
            qa_req_floor, qa_tok_floor = self._qa_reserve_floor()
            rem_reqs = self._daily_req_budget - (reqs_used + 1)
            rem_toks = self._daily_tok_budget - (toks_used + est_tokens)
            if rem_reqs < qa_req_floor or rem_toks < qa_tok_floor:
                raise QuotaExceededError("qa_floor", "remaining reserve protected for scheduled digest")

    async def _wait_for_rpm_token(self, is_reserved: bool) -> None:
        if is_reserved:
            self._reserved_waiters += 1
        try:
            while True:
                wait_sec = 0.0
                async with self._rpm_lock:
                    now_m = self._mono_fn()
                    elapsed = max(0.0, now_m - self._last_refill_mono)
                    self._tokens = min(self._burst_cap, self._tokens + elapsed * self._refill_per_sec)
                    self._last_refill_mono = now_m

                    if not is_reserved and self._reserved_waiters > 0:
                        wait_sec = 0.05
                    elif self._tokens >= 1.0:
                        self._tokens -= 1.0
                        return
                    else:
                        wait_sec = max(0.01, (1.0 - self._tokens) / self._refill_per_sec)
                await self._sleep_fn(wait_sec)
        finally:
            if is_reserved:
                self._reserved_waiters -= 1

    async def acquire(self, stage: str, est_tokens: int = 1500) -> str:
        """Reserve daily budget + acquire smoothed RPM token; return lease_id."""
        if stage not in _GENERAL_STAGES and stage not in _RESERVED_STAGES:
            raise ValueError(f"Unknown pipeline stage '{stage}'")
        est = max(1, int(est_tokens))
        cooldown = self.cooldown_remaining_sec()
        if cooldown > 0:
            raise RateLimitCooldownError(cooldown)

        now_ms = self._now_ms_fn()
        day_start_ms = utc_midnight_ms(now_ms)
        lease_id = uuid.uuid4().hex

        async with self._quota_lock:
            reqs_used, toks_used = await self._read_utc_usage(day_start_ms)
            self._check_budget(stage, est, reqs_used, toks_used)
            self._leases[lease_id] = (stage, est, day_start_ms)

        try:
            await self._wait_for_rpm_token(is_reserved=(stage in _RESERVED_STAGES))
        except BaseException:
            async with self._quota_lock:
                self._leases.pop(lease_id, None)
            raise
        cooldown = self.cooldown_remaining_sec()
        if cooldown > 0:
            async with self._quota_lock:
                self._leases.pop(lease_id, None)
            raise RateLimitCooldownError(cooldown)
        return lease_id

    async def release(self, lease_id: str, *, actual_tokens: int | None = None) -> None:
        """Release in-flight quota lease after LLM call finishes."""
        _ = actual_tokens
        async with self._quota_lock:
            self._leases.pop(lease_id, None)

    async def get_quota_snapshot(self) -> dict[str, Any]:
        """Return current UTC-enforced and UK-labeled quota state for /quota and /ask."""
        now_ms = self._now_ms_fn()
        day_start_ms = utc_midnight_ms(now_ms)
        async with self._quota_lock:
            reqs_used, toks_used = await self._read_utc_usage(day_start_ms)
        gen_req_lim, gen_tok_lim = self._general_limits()
        cooldown = self.cooldown_remaining_sec()
        general_paused = reqs_used >= gen_req_lim or toks_used >= gen_tok_lim
        exhausted = reqs_used >= self._daily_req_budget or toks_used >= self._daily_tok_budget
        if cooldown > 0:
            state = "THROTTLED"
        elif exhausted:
            state = "BUDGET_EXHAUSTED"
        elif general_paused:
            state = "BUDGET_PAUSED_GENERAL"
        else:
            state = "HEALTHY"
        return {
            "utc_date": ms_to_utc_date(now_ms),
            "uk_date": ms_to_uk_date(now_ms),
            "state": state,
            "requests_used": reqs_used,
            "tokens_used": toks_used,
            "daily_request_budget": self._daily_req_budget,
            "daily_token_budget": self._daily_tok_budget,
            "reserved_ratio": self._reserved_ratio,
            "general_request_limit": gen_req_lim,
            "general_token_limit": gen_tok_lim,
            "general_remaining_requests": max(0, gen_req_lim - reqs_used),
            "general_remaining_tokens": max(0, gen_tok_lim - toks_used),
            "reserved_remaining_requests": max(0, self._daily_req_budget - reqs_used),
            "reserved_remaining_tokens": max(0, self._daily_tok_budget - toks_used),
            "general_paused": general_paused,
            "cooldown_remaining_sec": round(cooldown, 2),
        }
