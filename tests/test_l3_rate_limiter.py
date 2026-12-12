"""Offline unit tests for L3 RateLimiter (RPM bucket, 20% reserve, BST/UTC boundary)."""

from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime

from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError, RateLimiter


class FakeDigestRepo:
    def __init__(self, requests: int = 0, prompt_tokens: int = 0, output_tokens: int = 0) -> None:
        self.requests = requests
        self.prompt_tokens = prompt_tokens
        self.output_tokens = output_tokens
        self.last_since_ms: int | None = None

    async def get_usage_since(self, since_ms: int) -> dict[str, int]:
        self.last_since_ms = since_ms
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.prompt_tokens + self.output_tokens,
        }


async def _noop_sleep(_: float) -> None:
    return None


class RateLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_general_pauses_at_80_percent_while_reserved_continues(self) -> None:
        # Budget: 100 reqs / 100,000 toks -> general limit 80 reqs / 80,000 toks.
        repo = FakeDigestRepo(requests=80, prompt_tokens=40_000, output_tokens=10_000)
        limiter = RateLimiter(
            repo, max_rpm=30, daily_request_budget=100, daily_token_budget=100_000,
            reserved_ratio=0.20, sleep_fn=_noop_sleep,
        )
        with self.assertRaises(QuotaExceededError) as ctx:
            await limiter.acquire("triage", est_tokens=500)
        self.assertEqual(ctx.exception.pool, "general")

        # Reserved stage (digest) must still succeed
        lease = await limiter.acquire("digest", est_tokens=2000)
        await limiter.release(lease, actual_tokens=1800)

        snap = await limiter.get_quota_snapshot()
        self.assertTrue(snap["general_paused"])
        self.assertEqual(snap["state"], "BUDGET_PAUSED_GENERAL")
        self.assertEqual(snap["reserved_remaining_requests"], 20)

    async def test_qa_subfloor_protects_digest_reserve(self) -> None:
        # Budget 100 reqs -> qa floor = max(2, 5) = 5 reqs
        repo = FakeDigestRepo(requests=96, prompt_tokens=10_000, output_tokens=5_000)
        limiter = RateLimiter(
            repo, max_rpm=30, daily_request_budget=100, daily_token_budget=100_000,
            reserved_ratio=0.20, sleep_fn=_noop_sleep,
        )
        with self.assertRaises(QuotaExceededError) as ctx:
            await limiter.acquire("qa", est_tokens=1000)
        self.assertEqual(ctx.exception.pool, "qa_floor")

        # Scheduled digest still gets the protected floor
        lease = await limiter.acquire("digest", est_tokens=1000)
        await limiter.release(lease)

    async def test_utc_midnight_alignment_during_uk_bst(self) -> None:
        # 2026-07-15 23:30:00 UTC == 2026-07-16 00:30:00 BST (new UK day, SAME UTC day!)
        bst_2330_utc = int(datetime(2026, 7, 15, 23, 30, 0, tzinfo=UTC).timestamp() * 1000)
        expected_utc_midnight = int(datetime(2026, 7, 15, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)

        repo = FakeDigestRepo(requests=1600)
        limiter = RateLimiter(
            repo, max_rpm=30, daily_request_budget=2000, daily_token_budget=5_000_000,
            now_ms_fn=lambda: bst_2330_utc, sleep_fn=_noop_sleep,
        )
        with self.assertRaises(QuotaExceededError):
            await limiter.acquire("extract", est_tokens=1000)
        self.assertEqual(repo.last_since_ms, expected_utc_midnight)

        snap = await limiter.get_quota_snapshot()
        self.assertEqual(snap["utc_date"], "2026-07-15")
        self.assertEqual(snap["uk_date"], "2026-07-16")

    async def test_in_flight_leases_prevent_overshoot_and_release_cleans_up(self) -> None:
        repo = FakeDigestRepo(requests=79, prompt_tokens=10_000, output_tokens=0)
        limiter = RateLimiter(
            repo, max_rpm=60, daily_request_budget=100, daily_token_budget=100_000,
            reserved_ratio=0.20, sleep_fn=_noop_sleep,
        )
        lease = await limiter.acquire("triage", est_tokens=500)
        with self.assertRaises(QuotaExceededError):
            await limiter.acquire("triage", est_tokens=500)
        await limiter.release(lease)
        lease2 = await limiter.acquire("triage", est_tokens=500)
        await limiter.release(lease2)

    async def test_cooldown_and_rpm_smoothing(self) -> None:
        now_m = 100.0
        sleeps: list[float] = []

        async def fake_sleep(dt: float) -> None:
            nonlocal now_m
            sleeps.append(dt)
            now_m += dt

        repo = FakeDigestRepo()
        limiter = RateLimiter(
            repo, max_rpm=30, daily_request_budget=100, daily_token_budget=100_000,
            mono_fn=lambda: now_m, sleep_fn=fake_sleep,
        )
        # Burst cap is min(30, 5) = 5; 6th immediate request must wait
        leases = [await limiter.acquire("triage", est_tokens=100) for _ in range(6)]
        for lid in leases:
            await limiter.release(lid)
        self.assertTrue(any(s > 0 for s in sleeps))

        limiter.set_cooldown(12.0)
        with self.assertRaises(RateLimitCooldownError):
            await limiter.acquire("triage", est_tokens=100)

    async def test_cooldown_activated_during_rpm_wait_rolls_back_lease(self) -> None:
        now_m = 0.0

        async def sleep_then_throttle(dt: float) -> None:
            nonlocal now_m
            now_m += dt
            limiter.set_cooldown(30.0)

        repo = FakeDigestRepo()
        limiter = RateLimiter(
            repo,
            max_rpm=1,
            daily_request_budget=100,
            daily_token_budget=100_000,
            mono_fn=lambda: now_m,
            sleep_fn=sleep_then_throttle,
        )
        first = await limiter.acquire("triage", est_tokens=100)
        with self.assertRaises(RateLimitCooldownError) as ctx:
            await limiter.acquire("triage", est_tokens=100)
        self.assertGreater(ctx.exception.cooldown_seconds, 0)
        self.assertEqual(set(limiter._leases), {first})


if __name__ == "__main__":
    unittest.main()
