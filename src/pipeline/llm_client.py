"""OpenAI-compatible async LLM client with retry, repair, and quota logging."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from src.common.schemas import StageName
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.config import EnvSettings
from src.engine.rate_limiter import RateLimiter
from src.pipeline.llm_compat import compact_schema, extract_tokens
from src.pipeline.llm_endpoints import Endpoint, EndpointRouter, endpoints_from
from src.pipeline.prompts import build_repair_prompts
from src.redaction import redact_text

logger = logging.getLogger(__name__)
TModel = TypeVar("TModel", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_BACKOFF_SCHEDULE = (2.0, 8.0, 30.0, 120.0)
_LENGTH_RETRY_CAP = 32768
_MAX_PARAM_RETRIES = 5
_REJECTIONS_BEFORE_COOLDOWN = 5
_REQUEST_REJECTED = frozenset({400, 413, 422})
# Optional extras: their failures say nothing about whether the text pipeline can go on.
_BEST_EFFORT_STAGES = frozenset({"html_translate", "photo_curate"})
_WORKER_STAGES = frozenset({"triage", "extract", "extract_map", "extract_reduce", "digest_brief", "html_translate"})
_SYNTHESIS_STAGES = frozenset(
    {
        "morning_brief", "morning_plan", "editor_desk", "digest_select", "digest_dossier", "digest", "weekly_meta", "qa",
        "photo_curate",
    }
)


class TransientLLMError(RuntimeError):
    """Raised on 429/5xx/network outages; must NOT increment raw_items.retry_count."""

    retry_after: float | None = None
    cooldown: float = 30.0


class UpstreamThrottleError(TransientLLMError):
    """Raised when provider sends a long Retry-After window."""


class SchemaValidationError(RuntimeError):
    """Raised when model output remains invalid JSON/schema after repair retry."""


class RequestRejectedError(SchemaValidationError):
    """Raised when the provider refuses one particular request, e.g. by content policy or length."""


def strip_code_fences(raw: str) -> str:
    """Strip surrounding ```json ... ``` markdown fences if present."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None


class LLMClient:
    """Async pure-text LLM client with zero tool declarations."""

    def __init__(
        self,
        settings: EnvSettings,
        rate_limiter: RateLimiter,
        digest_repo: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_sec: float = 120.0,
        synthesis_timeout_sec: float = 240.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        now_ms_fn: Callable[[], int] = now_utc_ms,
        worker_reasoning_effort: str | None = None,
        synthesis_reasoning_effort: str | None = None,
        mono_fn: Callable[[], float] = time.monotonic,
        on_switch: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._rate_limiter = rate_limiter
        self._digest_repo = digest_repo
        self._secrets = settings.secret_values()
        self._timeout_sec = float(timeout_sec)
        self._synthesis_timeout_sec = float(synthesis_timeout_sec)
        self._sleep_fn = sleep_fn
        self._jitter_fn = jitter_fn
        self._now_ms_fn = now_ms_fn
        self._worker_reasoning_effort = worker_reasoning_effort
        self._synthesis_reasoning_effort = synthesis_reasoning_effort
        self._router = EndpointRouter(endpoints_from(settings), mono_fn=mono_fn)
        self._on_switch = on_switch
        self.last_extraction_model = ""  # the backup may have answered, and entries record who wrote them
        self._rejected_in_a_row = 0
        self._session_header = settings.LLM_SESSION_HEADER
        self._client = httpx.AsyncClient(
            timeout=timeout_sec,
            follow_redirects=False,
            transport=transport,
            headers={"Content-Type": "application/json"},
        )

    async def close(self) -> None:
        """Close underlying httpx.AsyncClient."""
        await self._client.aclose()

    async def _log_usage(
        self,
        *,
        stage: str,
        prompt_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        latency_ms: int,
        success: bool,
        error_code: str | None,
        endpoint: Endpoint,
    ) -> None:
        ts_ms = self._now_ms_fn()
        await self._digest_repo.log_llm_usage(
            uk_date=ms_to_uk_date(ts_ms),
            stage=stage,
            model_name=self._model_for(stage, endpoint),
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            success=success,
            error_code=error_code,
            created_at_ms=ts_ms,
        )

    def _model_for(self, stage: str, endpoint: Endpoint | None = None) -> str:
        """Return the synthesis override model for synthesis stages, else the worker model."""
        target = endpoint or self._router.current()
        return target.synthesis_model if target.synthesis_model and stage in _SYNTHESIS_STAGES else target.model

    def _new_session_id(self, stage: str) -> str | None:
        return f"intel-hub-{stage}-{uuid.uuid4().hex[:12]}" if self._session_header else None

    def _timeout_for(self, stage: str) -> httpx.Timeout:
        """Return a stage-aware read timeout: synthesis and translation calls get the longer budget."""
        read_sec = (
            max(self._timeout_sec, self._synthesis_timeout_sec)
            if stage in _SYNTHESIS_STAGES or stage == "html_translate"
            else self._timeout_sec
        )
        return httpx.Timeout(connect=15.0, read=read_sec, write=30.0, pool=15.0)

    def _reasoning_effort_for(self, stage: str) -> str | None:
        if stage == "photo_curate":
            return self._worker_reasoning_effort or ("low" if self._synthesis_reasoning_effort else None)
        if stage in _WORKER_STAGES:
            return self._worker_reasoning_effort
        if stage in _SYNTHESIS_STAGES:
            return self._synthesis_reasoning_effort
        return None

    def _build_payload(
        self, system_prompt: str, user_prompt: str | list[dict[str, Any]], max_tokens: int, *, stage: str = "",
        endpoint: Endpoint | None = None,
    ) -> dict[str, Any]:
        target = endpoint or self._router.current()
        payload: dict[str, Any] = {
            "model": self._model_for(stage, target),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        effort = self._reasoning_effort_for(stage)
        if effort:
            payload["reasoning_effort"] = effort
        target.compat.prepare(payload)
        return payload

    async def _reject_http_status(self, resp: httpx.Response, *, stage: str, latency_ms: int, endpoint: Endpoint) -> None:
        """Log failed usage and raise the correct transient/throttle error for 429/5xx."""
        await self._log_usage(
            stage=stage, prompt_tokens=0, cached_tokens=0, output_tokens=0,
            latency_ms=latency_ms, success=False, error_code=f"HTTP_{resp.status_code}", endpoint=endpoint,
        )
        retry_after = _parse_retry_after(resp.headers)
        if resp.status_code == 429 and retry_after and retry_after > 300.0:
            capped = min(retry_after, 3600.0)
            throttled = UpstreamThrottleError(f"HTTP 429 Retry-After={capped:.0f}s")
            throttled.cooldown = capped
            raise throttled
        err = TransientLLMError(f"HTTP {resp.status_code}")
        err.retry_after = retry_after
        raise err

    async def _post_with_param_fallbacks(
        self, payload: dict[str, Any], headers: dict[str, str], stage: str, endpoint: Endpoint
    ) -> httpx.Response:
        """POST, retrying while an HTTP 400 names a parameter that can be dropped or lowered."""
        for _ in range(_MAX_PARAM_RETRIES):
            started = time.monotonic()
            resp = await self._client.post(
                endpoint.url, json=payload, headers=headers, timeout=self._timeout_for(stage))
            if resp.status_code != 400 or not endpoint.compat.adapt(payload, resp, stage):
                return resp
            await self._log_usage(
                stage=stage, prompt_tokens=0, cached_tokens=0, output_tokens=0,
                latency_ms=int((time.monotonic() - started) * 1000), success=False, error_code="PARAM_REJECTED",
                endpoint=endpoint)
        return await self._client.post(
            endpoint.url, json=payload, headers=headers, timeout=self._timeout_for(stage))

    def _client_error(self, status_code: int, stage: str, safe_err: str) -> Exception:
        """Map a 4xx: bad credentials stop everything, a refused request only fails itself."""
        message = f"LLM client error ({status_code}): {safe_err}"
        if stage in _BEST_EFFORT_STAGES:
            return UpstreamThrottleError(message)
        if status_code in _REQUEST_REJECTED:
            self._rejected_in_a_row += 1
            if self._rejected_in_a_row < _REJECTIONS_BEFORE_COOLDOWN:
                return RequestRejectedError(message)
        refused = UpstreamThrottleError(message)
        refused.cooldown = 300.0
        return refused

    async def _post_once(
        self,
        stage: str,
        system_prompt: str,
        user_prompt: str | list[dict[str, Any]],
        max_tokens: int,
        est_tokens: int,
        session_id: str | None,
        endpoint: Endpoint,
    ) -> tuple[str, str | None]:
        lease_id = await self._rate_limiter.acquire(stage, est_tokens=est_tokens)
        actual_tokens: int | None = None
        started = time.monotonic()
        payload = self._build_payload(system_prompt, user_prompt, max_tokens, stage=stage, endpoint=endpoint)
        req_headers = {"Authorization": f"Bearer {endpoint.api_key}"} | ({self._session_header: session_id} if session_id else {})
        try:
            resp = await self._post_with_param_fallbacks(payload, req_headers, stage, endpoint)
            latency_ms = int((time.monotonic() - started) * 1000)
            if resp.status_code == 429 or resp.status_code >= 500:
                await self._reject_http_status(resp, stage=stage, latency_ms=latency_ms, endpoint=endpoint)

            resp.raise_for_status()
            body = resp.json()
            p_tok, c_tok, o_tok = extract_tokens(body, payload)
            self._rejected_in_a_row = 0
            actual_tokens = p_tok + o_tok
            await self._log_usage(
                stage=stage, prompt_tokens=p_tok, cached_tokens=c_tok, output_tokens=o_tok,
                latency_ms=latency_ms, success=True, error_code=None, endpoint=endpoint,
            )
            choice = (body.get("choices") or [{}])[0]
            content = str((choice.get("message") or {}).get("content") or "")
            return content, choice.get("finish_reason")
        except ValueError as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            safe_err = redact_text(f"{type(exc).__name__}: {exc}", self._secrets)
            await self._log_usage(
                stage=stage, prompt_tokens=0, cached_tokens=0, output_tokens=0,
                latency_ms=latency_ms, success=False, error_code="INVALID_JSON", endpoint=endpoint,
            )
            raise TransientLLMError(f"LLM returned non-JSON HTTP 200 body: {safe_err}") from exc
        except httpx.HTTPError as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if isinstance(exc, httpx.HTTPStatusError):
                detail = f"{exc} | body={exc.response.text[:300]}"
            else:
                detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            safe_err = redact_text(detail, self._secrets)
            await self._log_usage(
                stage=stage, prompt_tokens=0, cached_tokens=0, output_tokens=0,
                latency_ms=latency_ms, success=False, endpoint=endpoint,
                error_code=f"HTTP_{status_code}" if status_code else type(exc).__name__,
            )
            if status_code in {401, 403} or status_code in _REQUEST_REJECTED:
                raise self._client_error(status_code, stage, safe_err) from exc
            raise TransientLLMError(f"LLM transport error: {safe_err}") from exc
        finally:
            await self._rate_limiter.release(lease_id, actual_tokens=actual_tokens)

    async def _post_with_backoff(
        self,
        stage: str,
        system_prompt: str,
        user_prompt: str | list[dict[str, Any]],
        max_tokens: int,
        est_tokens: int,
        session_id: str | None = None,
    ) -> tuple[str, str | None]:
        """Call the endpoint that is up; a call the main endpoint fails for good goes to the backup."""
        while True:
            endpoint = self._router.current()
            try:
                answer = await self._attempts(
                    stage, system_prompt, user_prompt, max_tokens, est_tokens, session_id, endpoint)
            except TransientLLMError as exc:
                if stage in _BEST_EFFORT_STAGES:  # extras never slow down or redirect the other stages
                    raise
                retry, notice = self._router.failed(endpoint, wait_sec=exc.cooldown)
                await self._announce(notice)
                if retry:
                    continue
                self._rate_limiter.set_cooldown(exc.cooldown)
                raise
            await self._announce(self._router.succeeded(endpoint))
            if stage.startswith("extract"):
                self.last_extraction_model = self._model_for(stage, endpoint)
            return answer

    async def _announce(self, notice: str | None) -> None:
        if notice:
            logger.warning("%s", notice)
            if self._on_switch is not None:
                await self._on_switch(notice)

    async def _attempts(
        self, stage: str, system_prompt: str, user_prompt: str | list[dict[str, Any]], max_tokens: int,
        est_tokens: int, session_id: str | None, endpoint: Endpoint,
    ) -> tuple[str, str | None]:
        last_exc: TransientLLMError | None = None
        last = 0 if self._router.is_trial(endpoint) else 2
        for attempt in range(last + 1):
            try:
                return await self._post_once(
                    stage, system_prompt, user_prompt, max_tokens, est_tokens, session_id, endpoint)
            except UpstreamThrottleError:
                raise
            except TransientLLMError as exc:
                last_exc = exc
                if attempt == last:
                    break
                retry_after = exc.retry_after
                base_wait = retry_after if retry_after is not None else _BACKOFF_SCHEDULE[attempt]
                delay = min(300.0, float(base_wait) * self._jitter_fn(0.75, 1.25))
                logger.warning("LLM transient error (%s), backing off %.2fs", exc, delay)
                await self._sleep_fn(delay)
        assert last_exc is not None
        raise last_exc

    def _validate_schema(self, raw_content: str, schema_cls: type[TModel]) -> TModel:
        cleaned = strip_code_fences(raw_content)
        data = json.loads(cleaned)
        return schema_cls.model_validate(data)

    async def complete_json(
        self,
        *,
        stage: StageName | str,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[TModel],
        max_tokens: int = 2048,
        allow_repair: bool = True,
        est_tokens: int | None = None,
    ) -> TModel:
        """Execute pure-text JSON completion with truncation retry and 1-shot schema repair."""
        est = est_tokens or max(300, (len(system_prompt) + len(user_prompt)) // 3 + max_tokens)
        session_id = self._new_session_id(stage)
        content, finish_reason = await self._post_with_backoff(
            stage, system_prompt, user_prompt, max_tokens, est, session_id
        )

        if finish_reason == "length":
            expanded = max(max_tokens, min(int(max_tokens * 1.5), _LENGTH_RETRY_CAP))
            brevity_prompt = f"{user_prompt}\n\nIMPORTANT: Keep all text fields concise to fit complete JSON."
            content, finish_reason = await self._post_with_backoff(
                stage, system_prompt, brevity_prompt, expanded, est + 512, session_id
            )

        try:
            return self._validate_schema(content, schema_cls)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            if not allow_repair:
                raise SchemaValidationError(f"Schema validation failed ({stage}): {exc}") from exc
            rep_sys, rep_user = build_repair_prompts(
                content, str(exc), compact_schema(schema_cls.model_json_schema())
            )
            repaired_raw, _ = await self._post_with_backoff(
                stage, rep_sys, rep_user, max_tokens, max(300, len(rep_user) // 3 + max_tokens), session_id
            )
            try:
                return self._validate_schema(repaired_raw, schema_cls)
            except (json.JSONDecodeError, ValidationError, ValueError) as repair_exc:
                raise SchemaValidationError(
                    f"Schema validation failed after repair ({stage}): {repair_exc}"
                ) from repair_exc

    async def complete_json_multimodal(
        self, *, stage: StageName | str, system_prompt: str, user_content: list[dict[str, Any]],
        schema_cls: type[TModel], max_tokens: int = 1024, est_tokens: int | None = None,
    ) -> TModel:
        """Execute a vision-capable JSON completion with OpenAI-style content blocks (no repair)."""
        est = est_tokens or 2500
        session_id = self._new_session_id(stage)
        content, finish_reason = await self._post_with_backoff(stage, system_prompt, user_content, max_tokens, est, session_id)
        try:
            return self._validate_schema(content, schema_cls)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            error: Exception = exc
            cleaned = strip_code_fences(content)
            start, end = cleaned.find("{"), cleaned.rfind("}")
            if start != -1 and end > start:
                try:
                    return self._validate_schema(cleaned[start : end + 1], schema_cls)
                except (json.JSONDecodeError, ValidationError, ValueError) as inner:
                    error = inner
            raise SchemaValidationError(
                f"Schema validation failed ({stage}, finish={finish_reason}, len={len(content)}): {error}"
            ) from error
