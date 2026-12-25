"""Search, timeline, latest briefing and health (L5)."""

from __future__ import annotations

import logging
import time
from typing import Any, Protocol

from aiohttp import web

from src.api import models
from src.api.auth import ApiError
from src.api.parsing import parse_query, reply
from src.engine.query_service import QueryService

logger = logging.getLogger(__name__)


class DbHealthProtocol(Protocol):
    async def ping(self) -> bool: ...


class RawStatusProtocol(Protocol):
    async def count_by_status(self) -> dict[str, int]: ...


def public_entry(row: dict[str, Any]) -> dict[str, Any]:
    """Return the documented fields of an archive entry."""
    fields = models.EntityRef.model_fields
    return {
        **{name: row.get(name) for name in models.IntelEntry.model_fields},
        "published_at_estimated": bool(row.get("published_at_estimated", False)),
        "entities": [{name: entity[name] for name in fields} for entity in row.get("entities", [])],
    }


def public_digest(digest: dict[str, Any]) -> dict[str, Any]:
    """Expose the documented fields only: no file paths and no delivery bookkeeping."""
    issue_key = str(digest["uk_date"])
    return {
        **{name: digest.get(name) for name in models.LatestDigest.model_fields},
        "issue_date": issue_key[:10],
        "edition": issue_key[11:] or None,
    }


class QueryRoutes:
    """The read endpoints that existed before 0.9.0; their fields and parameters stay as they were."""

    def __init__(
        self, query_service: QueryService, db: DbHealthProtocol, raw_repo: RawStatusProtocol,
        *, started_mono: float | None = None,
    ) -> None:
        self._query = query_service
        self._db = db
        self._raw_repo = raw_repo
        self._boot_mono = time.monotonic() if started_mono is None else started_mono

    async def intel(self, request: web.Request) -> web.Response:
        """Search entries, best match or newest publication first."""
        query = parse_query(request, models.IntelQuery)
        total, rows = await self._query.search_intel(
            canonical_id=query.entity, **query.model_dump(exclude={"entity"}))
        return reply(models.IntelPage(
            total=total, limit=query.limit, offset=query.offset,
            items=[models.IntelEntry.model_validate(public_entry(row)) for row in rows]))

    async def timeline(self, request: web.Request) -> web.Response:
        """What was reported about one entity, in order."""
        canonical_id = request.match_info["canonical_id"].strip()
        if not canonical_id:
            raise ApiError(400, "INVALID_PAYLOAD", "Entity canonical_id is required")
        query = parse_query(request, models.TimelineQuery)
        timeline = await self._query.get_entity_timeline(canonical_id, **query.model_dump())
        if timeline is None:
            raise ApiError(404, "NOT_FOUND", f"Entity '{canonical_id}' not found")
        return reply(models.Timeline.model_validate(timeline))

    async def latest_digest(self, request: web.Request) -> web.Response:
        """The newest briefing, or the last one of a day."""
        digest = await self._query.get_latest_digest(uk_date=parse_query(request, models.LatestDigestQuery).uk_date)
        if digest is None:
            raise ApiError(404, "NOT_FOUND", "Digest not found")
        return reply(models.LatestDigest.model_validate(public_digest(digest)))

    async def health(self, _request: web.Request) -> web.Response:
        """Liveness for monitoring; needs no token."""
        db_ok = await self._db.ping()
        pending, latest_key = 0, None
        if db_ok:
            try:
                pending = int((await self._raw_repo.count_by_status()).get("PENDING", 0))
                latest = await self._query.get_latest_digest()
                latest_key = str(latest["uk_date"]) if latest else None
            except Exception as exc:
                logger.warning("Health metadata query failed: %s", exc)
                db_ok = False
        return reply(models.Health(
            status="ok" if db_ok else "degraded", db_ok=db_ok, pending_raw_items=pending, last_digest_date_uk=latest_key,
            uptime_sec=max(0, int(time.monotonic() - self._boot_mono))), status=200 if db_ok else 503)
