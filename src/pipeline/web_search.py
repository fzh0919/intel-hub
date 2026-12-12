"""Tavily real-time web search client with persistent monthly counter and least-used key rotation (L4)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal

import httpx

from src.common.time_utils import ms_to_uk_date, ms_to_utc_month, now_utc_ms, utc_month_start_ms
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_TAVILY_ENDPOINT = "https://api.tavily.com/search"
_STAGE_NAME = "tavily_search"
_QUOTA_EXHAUSTED_CODES = frozenset({432, 433})
_FAILOVER_CODES = frozenset({401, 403, 429, 432, 433, 500, 502, 503, 504})


def _slot_name(index: int) -> str:
    return f"tavily-key-{index + 1}"


class TavilySearchClient:
    """Async Tavily client tracking per-key monthly credits and failing over across configured keys."""

    def __init__(
        self,
        api_keys: Sequence[str],
        *,
        digest_repo: Any | None = None,
        monthly_limit_per_key: int = 1000,
        max_results: int = 5,
        timeout_sec: float = 12.0,
        transport: httpx.AsyncBaseTransport | None = None,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        secrets: Sequence[str] = (),
    ) -> None:
        self._keys: tuple[str, ...] = tuple(k.strip() for k in api_keys if k and k.strip())
        self._digest_repo = digest_repo
        self._monthly_limit = max(1, int(monthly_limit_per_key))
        self._max_results = max(1, min(10, int(max_results)))
        self._now_ms_fn = now_ms_fn
        self._secrets: tuple[str, ...] = tuple(dict.fromkeys([*secrets, *self._keys]))
        self._mem_counts: dict[str, dict[str, int]] = {}
        self._exhausted_month: dict[str, str] = {}
        self._invalid_slots: set[int] = set()
        self._rr_cursor: int = 0
        self._daily_used: dict[str, int] = {}
        self._client = httpx.AsyncClient(
            timeout=timeout_sec,
            follow_redirects=False,
            transport=transport,
            headers={"Content-Type": "application/json"},
        )

    @property
    def enabled(self) -> bool:
        """Return True when at least one Tavily API key is configured."""
        return bool(self._keys)

    async def close(self) -> None:
        """Close underlying httpx.AsyncClient."""
        await self._client.aclose()

    async def _load_month_counts(self, ts_ms: int) -> dict[str, int]:
        month = ms_to_utc_month(ts_ms)
        mem = dict(self._mem_counts.get(month, {}))
        if self._digest_repo is not None and hasattr(self._digest_repo, "get_stage_counts_by_model"):
            db_counts = await self._digest_repo.get_stage_counts_by_model(_STAGE_NAME, utc_month_start_ms(ts_ms))
            for slot, cnt in db_counts.items():
                mem[slot] = max(mem.get(slot, 0), int(cnt))
        return mem

    async def _record_call(
        self,
        *,
        slot: str,
        ts_ms: int,
        latency_ms: int,
        success: bool,
        error_code: str | None,
    ) -> None:
        month = ms_to_utc_month(ts_ms)
        if success:
            bucket = self._mem_counts.setdefault(month, {})
            bucket[slot] = bucket.get(slot, 0) + 1
        if self._digest_repo is not None and hasattr(self._digest_repo, "log_llm_usage"):
            try:
                await self._digest_repo.log_llm_usage(
                    uk_date=ms_to_uk_date(ts_ms),
                    stage=_STAGE_NAME,
                    model_name=slot,
                    prompt_tokens=0,
                    cached_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    success=success,
                    error_code=error_code,
                    created_at_ms=ts_ms,
                )
            except Exception as exc:  # usage logging is best-effort only
                logger.warning(
                    "Tavily usage log failed (%s): %s",
                    slot,
                    redact_text(f"{type(exc).__name__}: {exc}", self._secrets),
                )

    def _build_snapshot(self, month: str, counts: dict[str, int]) -> dict[str, Any]:
        keys_info: list[dict[str, Any]] = []
        total_used = 0
        for idx in range(len(self._keys)):
            slot = _slot_name(idx)
            used = int(counts.get(slot, 0))
            exhausted = used >= self._monthly_limit or self._exhausted_month.get(slot) == month
            keys_info.append(
                {
                    "slot": slot,
                    "label": f"Key#{idx + 1}",
                    "used": used,
                    "limit": self._monthly_limit,
                    "exhausted": exhausted,
                    "invalid": idx in self._invalid_slots,
                }
            )
            total_used += used
        return {
            "enabled": self.enabled,
            "month": month,
            "key_limit": self._monthly_limit,
            "keys": keys_info,
            "total_used": total_used,
            "total_limit": self._monthly_limit * len(self._keys),
        }

    async def get_usage_snapshot(self) -> dict[str, Any]:
        """Return current UTC-month per-key credit counters for /quota and /ask footer."""
        ts_ms = self._now_ms_fn()
        month = ms_to_utc_month(ts_ms)
        counts = await self._load_month_counts(ts_ms) if self.enabled else {}
        return self._build_snapshot(month, counts)

    async def get_daily_used_count(self, uk_date: str) -> int:
        """Return the in-memory count of successful Tavily calls for a UK date."""
        return int(self._daily_used.get(uk_date, 0))

    def _candidate_indices(self, counts: dict[str, int], month: str) -> list[int]:
        """Order eligible key slots by least-used count, rotating ties from the cursor."""
        total = len(self._keys)
        eligible = [
            idx
            for idx in range(total)
            if idx not in self._invalid_slots
            and counts.get(_slot_name(idx), 0) < self._monthly_limit
            and self._exhausted_month.get(_slot_name(idx)) != month
        ]
        return sorted(
            eligible,
            key=lambda idx: (counts.get(_slot_name(idx), 0), (idx - self._rr_cursor) % total),
        )

    def _mark_success(self, idx: int, slot: str, counts: dict[str, int], ts_ms: int) -> None:
        self._rr_cursor = (idx + 1) % len(self._keys)
        uk_date = ms_to_uk_date(ts_ms)
        self._daily_used[uk_date] = self._daily_used.get(uk_date, 0) + 1
        counts[slot] = counts.get(slot, 0) + 1

    def _failure_status(self, attempted: bool, last_error: str | None) -> str:
        if self._keys and all(idx in self._invalid_slots for idx in range(len(self._keys))):
            return "invalid_keys"
        if not attempted or last_error in {"HTTP_432", "HTTP_433"}:
            return "exhausted"
        return "rate_limited" if last_error == "HTTP_429" else "error"

    async def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        topic: Literal["general", "news"] = "general",
        days: int | None = None,
        time_range: Literal["day", "week", "month", "year"] | None = None,
        include_domains: Sequence[str] | None = None,
        exclude_domains: Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Run a 1-credit basic Tavily search with least-used key rotation and quota failover."""
        ts_ms = self._now_ms_fn()
        month = ms_to_utc_month(ts_ms)
        if not self.enabled:
            return [], {**self._build_snapshot(month, {}), "used_slot": None, "status": "disabled"}

        try:
            counts = await self._load_month_counts(ts_ms)
            limit = max_results if max_results is not None else self._max_results
            last_error: str | None = None
            attempted = False

            for idx in self._candidate_indices(counts, month):
                attempted = True
                slot = _slot_name(idx)
                results, err_code, retry_next = await self._post_search(
                    self._keys[idx],
                    slot,
                    query,
                    limit,
                    ts_ms,
                    month,
                    key_index=idx,
                    topic=topic,
                    days=days,
                    time_range=time_range,
                    include_domains=include_domains,
                    exclude_domains=exclude_domains,
                )
                if err_code is None:
                    self._mark_success(idx, slot, counts, ts_ms)
                    snap = self._build_snapshot(month, counts)
                    return results, {**snap, "used_slot": slot, "used_label": f"Key#{idx + 1}", "status": "ok"}
                last_error = err_code
                if not retry_next:
                    break

            snap = self._build_snapshot(month, counts)
            status = self._failure_status(attempted, last_error)
            return [], {**snap, "used_slot": None, "status": status, "error": last_error}
        except Exception as exc:  # Tavily is optional; /ask must survive any counter/IO failure
            logger.warning(
                "Tavily search failed unexpectedly: %s",
                redact_text(f"{type(exc).__name__}: {exc}", self._secrets),
            )
            snap = self._build_snapshot(month, dict(self._mem_counts.get(month, {})))
            return [], {**snap, "used_slot": None, "status": "error", "error": type(exc).__name__}

    @staticmethod
    def _build_search_payload(
        api_key: str,
        query: str,
        max_results: int,
        *,
        topic: Literal["general", "news"],
        days: int | None,
        time_range: Literal["day", "week", "month", "year"] | None,
        include_domains: Sequence[str] | None,
        exclude_domains: Sequence[str] | None,
    ) -> dict[str, Any]:
        """Build a 1-credit basic search payload, omitting empty optional filters."""
        payload: dict[str, Any] = {
            "api_key": api_key,
            "query": query[:400],
            "search_depth": "basic",
            "max_results": max_results,
            "include_answer": False,
            "include_raw_content": False,
            "topic": topic,
        }
        if days is not None:
            payload["days"] = int(days)
        if time_range is not None:
            payload["time_range"] = time_range
        if include_domains:
            payload["include_domains"] = list(include_domains)
        if exclude_domains:
            payload["exclude_domains"] = list(exclude_domains)
        return payload

    @staticmethod
    def _parse_results(body: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "title": str(item.get("title") or "Untitled").strip()[:200],
                "url": str(item.get("url") or "").strip(),
                "content": str(item.get("content") or "").strip()[:1200],
                "published_date": item.get("published_date"),
                "score": float(item.get("score") or 0.0),
            }
            for item in (body.get("results") or [])
            if isinstance(item, dict) and item.get("url")
        ]

    async def _post_search(
        self,
        api_key: str,
        slot: str,
        query: str,
        max_results: int,
        ts_ms: int,
        month: str,
        *,
        key_index: int,
        topic: Literal["general", "news"] = "general",
        days: int | None = None,
        time_range: Literal["day", "week", "month", "year"] | None = None,
        include_domains: Sequence[str] | None = None,
        exclude_domains: Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        payload = self._build_search_payload(
            api_key,
            query,
            max_results,
            topic=topic,
            days=days,
            time_range=time_range,
            include_domains=include_domains,
            exclude_domains=exclude_domains,
        )
        started = time.monotonic()
        try:
            resp = await self._client.post(_TAVILY_ENDPOINT, json=payload)
            latency_ms = int((time.monotonic() - started) * 1000)
            if resp.status_code != 200:
                code = f"HTTP_{resp.status_code}"
                await self._record_call(slot=slot, ts_ms=ts_ms, latency_ms=latency_ms, success=False, error_code=code)
                if resp.status_code in _QUOTA_EXHAUSTED_CODES:
                    self._exhausted_month[slot] = month
                if resp.status_code in {401, 403}:
                    self._invalid_slots.add(key_index)
                retry_next = resp.status_code in _FAILOVER_CODES
                logger.warning("Tavily %s failed (%s); failover=%s", slot, code, retry_next)
                return [], code, retry_next

            body = resp.json()
            await self._record_call(slot=slot, ts_ms=ts_ms, latency_ms=latency_ms, success=True, error_code=None)
            return self._parse_results(body), None, False
        except (httpx.HTTPError, ValueError) as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            safe_err = redact_text(str(exc), self._secrets)
            code = type(exc).__name__
            await self._record_call(slot=slot, ts_ms=ts_ms, latency_ms=latency_ms, success=False, error_code=code)
            logger.warning("Tavily %s transport/parse error: %s", slot, safe_err)
            return [], code, False
