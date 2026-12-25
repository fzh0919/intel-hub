"""Split-token Bearer auth, error envelope, and body validation helpers (L5)."""

from __future__ import annotations

import hmac
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Literal, TypeVar

from aiohttp import web
from aiohttp.typedefs import Middleware
from pydantic import BaseModel, ValidationError

from src.redaction import redact_text

logger = logging.getLogger(__name__)

AuthScope = Literal["ingest", "read"]
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
TModel = TypeVar("TModel", bound=BaseModel)


class ApiError(Exception):
    """Typed HTTP error mapped to INTERNAL_API_CONTRACT.md error envelope."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def json_error(status: int, code: str, message: str) -> web.Response:
    """Build standard JSON error response without leaking secrets."""
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
    )


def _extract_bearer_token(auth_header: str | None) -> str | None:
    if not auth_header:
        return None
    scheme, sep, token = auth_header.strip().partition(" ")
    if not sep or scheme.lower() != "bearer":
        return None
    cleaned = token.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    return cleaned


class TokenAuthenticator:
    """Constant-time split Bearer token authenticator (ingest vs read)."""

    def __init__(self, ingest_token: str, read_token: str) -> None:
        if not ingest_token or not read_token or ingest_token == read_token:
            raise ValueError("ingest_token and read_token must be non-empty and distinct")
        self._ingest_bytes = ingest_token.encode("utf-8")
        self._read_bytes = read_token.encode("utf-8")

    def verify(self, auth_header: str | None, required_scope: AuthScope) -> None:
        """Validate Bearer token in constant time; raise ApiError 401 or 403 on failure."""
        token = _extract_bearer_token(auth_header)
        if token is None:
            raise ApiError(401, "UNAUTHORIZED", "Missing or invalid Bearer token")

        token_bytes = token.encode("utf-8")
        matches_ingest = hmac.compare_digest(token_bytes, self._ingest_bytes)
        matches_read = hmac.compare_digest(token_bytes, self._read_bytes)

        if not (matches_ingest or matches_read):
            raise ApiError(401, "UNAUTHORIZED", "Missing or invalid Bearer token")
        if required_scope == "ingest" and not matches_ingest:
            raise ApiError(403, "FORBIDDEN_SCOPE", "Token lacks ingest write scope")
        if required_scope == "read" and not matches_read:
            raise ApiError(403, "FORBIDDEN_SCOPE", "Token lacks read scope")


def resolve_required_scope(path: str) -> AuthScope | Literal["public"]:
    """Determine required token scope from API route path."""
    if path == "/api/v1/health":
        return "public"
    if path == "/api/v1/ingest" or path.startswith("/api/v1/ingest/"):
        return "ingest"
    return "read"


def create_error_middleware(secrets: Iterable[str] = (), ops_notifier: Any = None) -> Middleware:
    """Convert ApiError and unexpected failures into standard error envelopes."""
    secret_tuple = tuple(secrets)

    @web.middleware
    async def error_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        try:
            return await handler(request)
        except ApiError as exc:
            return json_error(exc.status, exc.code, redact_text(exc.message, secret_tuple))
        except web.HTTPException as exc:
            code = "PAYLOAD_TOO_LARGE" if exc.status == 413 else "HTTP_ERROR"
            return json_error(exc.status, code, redact_text(exc.reason or "Request failed", secret_tuple))
        except Exception as exc:
            safe_err = redact_text(str(exc), secret_tuple)
            logger.exception("Unhandled API error on %s %s: %s", request.method, request.path, safe_err)
            if ops_notifier is not None:
                try:
                    await ops_notifier.send(
                        f"API 500 on {request.method} {request.path}: {safe_err[:300]}",
                        severity="WARN",
                        alert_key=f"api_500_{request.path}",
                    )
                except Exception as alert_exc:
                    logger.warning(
                        "ops-notify API 500 alert failed: %s",
                        redact_text(str(alert_exc), secret_tuple),
                    )
            return json_error(500, "INTERNAL_ERROR", "Internal server error")

    return error_middleware


def create_auth_middleware(authenticator: TokenAuthenticator) -> Middleware:
    """Enforce split Bearer scope on /api/v1/* except /api/v1/health."""

    @web.middleware
    async def auth_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        scope = resolve_required_scope(request.path)
        if scope != "public":
            authenticator.verify(request.headers.get("Authorization"), scope)
        return await handler(request)

    return auth_middleware


def _is_oversize_validation_error(exc: ValidationError) -> bool:
    for err in exc.errors():
        err_type = err.get("type", "")
        loc = err.get("loc", ())
        if err_type in {"string_too_long", "too_long"} and any(part in {"text", "items"} for part in loc):
            return True
    return False


async def parse_json_body(
    request: web.Request,
    model_cls: type[TModel],
    *,
    max_bytes: int = 2_097_152,
) -> TModel:
    """Stream-bounded JSON body read + Pydantic v2 validation."""
    if request.content_length is not None and request.content_length > max_bytes:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Request body exceeds {max_bytes} byte limit")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.content.iter_chunked(65_536):
        total += len(chunk)
        if total > max_bytes:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Request body exceeds {max_bytes} byte limit")
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    if not raw_bytes:
        raise ApiError(400, "INVALID_PAYLOAD", "Request body cannot be empty")

    try:
        return model_cls.model_validate_json(raw_bytes)
    except ValidationError as exc:
        if _is_oversize_validation_error(exc):
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Text exceeds 200,000 chars or batch exceeds 50 items") from exc
        first: Mapping[str, Any] = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = first.get("msg", "Invalid JSON payload")
        detail = f"{loc}: {msg}" if loc else msg
        raise ApiError(400, "INVALID_PAYLOAD", detail) from exc


class IngestRateGuard:
    """In-memory sliding-window safeguard against runaway edge pusher loops."""

    def __init__(self, max_requests: int = 120, window_sec: float = 60.0) -> None:
        self._max_requests = max_requests
        self._window_sec = window_sec
        self._timestamps: deque[float] = deque()

    def check_or_raise(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        cutoff = current - self._window_sec
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self._max_requests:
            raise ApiError(429, "RATE_LIMITED", "Ingest rate limit exceeded; retry later")
        self._timestamps.append(current)
