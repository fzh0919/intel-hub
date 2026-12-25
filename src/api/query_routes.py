"""Read and health endpoints for cross-project HTTP consumption (L5)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Protocol

from aiohttp import web

from src.api.auth import ApiError
from src.common.topics import ACTIVE_TOPICS
from src.engine.query_service import QueryService

logger = logging.getLogger(__name__)
_DIGEST_FIELDS = (
    "status", "window_start_ms", "window_end_ms", "item_count", "digest_markdown",
    "created_at_ms", "telegram_sent_at_ms",
)

_VALID_ENTITY_TYPES = frozenset({"TICKER", "COMPANY", "MACRO", "TECH", "TOPIC"})
_UK_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:-(?:am|pm))?$")


class DbHealthProtocol(Protocol):
    async def ping(self) -> bool: ...


class RawStatusProtocol(Protocol):
    async def count_by_status(self) -> dict[str, int]: ...


def _parse_int_param(
    query: Any,
    name: str,
    *,
    default: int | None,
    min_val: int,
    max_val: int | None = None,
) -> int | None:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ApiError(400, "INVALID_PAYLOAD", f"Query parameter '{name}' must be an integer") from exc
    if val < min_val or (max_val is not None and val > max_val):
        bound = f"[{min_val}, {max_val}]" if max_val is not None else f">= {min_val}"
        raise ApiError(400, "INVALID_PAYLOAD", f"Query parameter '{name}' must be {bound}")
    return val


def _format_intel_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "topic": row["topic"],
        "importance_score": row["importance_score"],
        "stance": row["stance"],
        "title_zh": row["title_zh"],
        "summary_zh": row["summary_zh"],
        "key_claims": row["key_claims"],
        "catalysts": row["catalysts"],
        "entities": [
            {
                "entity_type": ent["entity_type"],
                "canonical_id": ent["canonical_id"],
                "display_name": ent["display_name"],
                "sentiment": ent["sentiment"],
            }
            for ent in row.get("entities", [])
        ],
        "source_type": row["source_type"],
        "source_id": row["source_id"],
        "author": row["author"],
        "url": row["url"],
        "published_at_ms": row["published_at_ms"],
        "published_at_estimated": bool(row.get("published_at_estimated", False)),
        "extracted_at_ms": row["extracted_at_ms"],
        "prompt_version": row["prompt_version"],
    }


def _make_intel_handler(query_service: QueryService):
    async def handle_intel_search(request: web.Request) -> web.Response:
        q_params = request.query
        topic = q_params.get("topic") or None
        if topic is not None and topic not in ACTIVE_TOPICS:
            raise ApiError(400, "INVALID_PAYLOAD", f"Invalid topic '{topic}'")

        entity_type = q_params.get("entity_type") or None
        if entity_type is not None:
            entity_type = entity_type.upper()
            if entity_type not in _VALID_ENTITY_TYPES:
                raise ApiError(400, "INVALID_PAYLOAD", f"Invalid entity_type '{entity_type}'")

        keyword = (q_params.get("q") or "").strip() or None
        if keyword and len(keyword) > 200:
            raise ApiError(400, "INVALID_PAYLOAD", "Query parameter 'q' exceeds 200 chars")

        since_ms = _parse_int_param(q_params, "since_ms", default=None, min_val=0)
        until_ms = _parse_int_param(q_params, "until_ms", default=None, min_val=0)
        min_score = _parse_int_param(q_params, "min_score", default=1, min_val=1, max_val=10)
        limit = _parse_int_param(q_params, "limit", default=20, min_val=1, max_val=100)
        offset = _parse_int_param(q_params, "offset", default=0, min_val=0)
        assert min_score is not None and limit is not None and offset is not None

        total, rows = await query_service.search_intel(
            topic=topic,
            canonical_id=q_params.get("entity") or None,
            entity_type=entity_type,
            q=keyword,
            since_ms=since_ms,
            until_ms=until_ms,
            min_score=min_score,
            limit=limit,
            offset=offset,
        )
        return web.json_response(
            {"total": total, "limit": limit, "offset": offset, "items": [_format_intel_item(row) for row in rows]}
        )

    return handle_intel_search


def _make_timeline_handler(query_service: QueryService):
    async def handle_entity_timeline(request: web.Request) -> web.Response:
        canonical_id = request.match_info.get("canonical_id", "").strip()
        if not canonical_id:
            raise ApiError(400, "INVALID_PAYLOAD", "Entity canonical_id is required")
        days = _parse_int_param(request.query, "days", default=30, min_val=1, max_val=180)
        min_score = _parse_int_param(request.query, "min_score", default=6, min_val=1, max_val=10)
        limit = _parse_int_param(request.query, "limit", default=30, min_val=1, max_val=100)
        assert days is not None and min_score is not None and limit is not None

        timeline = await query_service.get_entity_timeline(
            canonical_id, days=days, min_score=min_score, limit=limit
        )
        if timeline is None:
            raise ApiError(404, "NOT_FOUND", f"Entity '{canonical_id}' not found")
        return web.json_response(timeline)

    return handle_entity_timeline


def _public_digest(digest: dict[str, Any]) -> dict[str, Any]:
    """Expose the documented fields only: no file paths and no delivery bookkeeping."""
    issue_key = str(digest["uk_date"])
    issue_date, edition = issue_key[:10], issue_key[11:]
    return {
        "uk_date": issue_key,
        "issue_date": issue_date,
        "edition": edition or None,
        **{name: digest.get(name) for name in _DIGEST_FIELDS},
    }


def _make_digest_handler(query_service: QueryService):
    async def handle_latest_digest(request: web.Request) -> web.Response:
        uk_date = (request.query.get("uk_date") or "").strip() or None
        if uk_date is not None and not _UK_DATE_RE.match(uk_date):
            raise ApiError(400, "INVALID_PAYLOAD", "Query parameter 'uk_date' must be YYYY-MM-DD")
        digest = await query_service.get_latest_digest(uk_date=uk_date)
        if digest is None:
            raise ApiError(404, "NOT_FOUND", "Digest not found")
        return web.json_response(_public_digest(digest))

    return handle_latest_digest


def _make_health_handler(
    query_service: QueryService,
    db: DbHealthProtocol,
    raw_repo: RawStatusProtocol,
    boot_mono: float,
):
    async def handle_health(_request: web.Request) -> web.Response:
        uptime_sec = max(0, int(time.monotonic() - boot_mono))
        db_ok = await db.ping()
        pending_count = 0
        last_digest_date_uk: str | None = None
        if db_ok:
            try:
                counts = await raw_repo.count_by_status()
                pending_count = int(counts.get("PENDING", 0))
                latest = await query_service.get_latest_digest()
                last_digest_date_uk = str(latest["uk_date"]) if latest else None
            except Exception as exc:
                logger.warning("Health metadata query failed: %s", exc)
                db_ok = False
        payload = {
            "status": "ok" if db_ok else "degraded",
            "db_ok": db_ok,
            "pending_raw_items": pending_count,
            "last_digest_date_uk": last_digest_date_uk,
            "uptime_sec": uptime_sec,
        }
        return web.json_response(payload, status=200 if db_ok else 503)

    return handle_health


def register_query_routes(
    router: web.UrlDispatcher,
    query_service: QueryService,
    db: DbHealthProtocol,
    raw_repo: RawStatusProtocol,
    *,
    started_mono: float | None = None,
) -> None:
    """Register GET /api/v1/intel, /entities/{id}/timeline, /digests/latest, /health."""
    boot_mono = time.monotonic() if started_mono is None else started_mono
    router.add_get("/api/v1/intel", _make_intel_handler(query_service))
    router.add_get("/api/v1/entities/{canonical_id}/timeline", _make_timeline_handler(query_service))
    router.add_get("/api/v1/digests/latest", _make_digest_handler(query_service))
    router.add_get("/api/v1/health", _make_health_handler(query_service, db, raw_repo, boot_mono))
