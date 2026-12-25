"""Everything the hub has stored, one page at a time: entries, briefings, stories, events, reviews, usage (L5)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from aiohttp import web
from pydantic import BaseModel

from src.api import models
from src.api.auth import ApiError
from src.api.parsing import parse_query, reply
from src.api.query_routes import public_entry
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.engine.query_service import QueryService
from src.storage.db.catalog_repo import CatalogRepo
from src.storage.db.raw_repo import RawRepo

Handler = Callable[[web.Request], Awaitable[web.Response]]
_DAY_MS = 86_400_000


def _next(rows: Sequence[dict[str, Any]], limit: int, key: str) -> Any:
    """Return the key the next page continues after; None on the last page."""
    return rows[limit - 1][key] if len(rows) > limit else None


def _picked(model: type[BaseModel], row: dict[str, Any], /, **renamed: Any) -> dict[str, Any]:
    """Keep the documented fields of a stored row, so that no path or delivery state gets out."""
    return {name: renamed[name] if name in renamed else row.get(name) for name in model.model_fields}


def _issue_fields(issue_key: str) -> dict[str, Any]:
    return {"issue_key": issue_key, "issue_date": issue_key[:10], "edition": issue_key[11:] or None}


def _story(row: dict[str, Any]) -> dict[str, Any]:
    evidence = (row.get("enrichment_stats") or {}).get("evidence")
    issue = _issue_fields(str(row["run_key"]))
    issue["edition"] = issue["edition"] or ("am" if row["edition"] == "morning" else "pm")
    return _picked(
        models.Story, row, **issue, facts=row["facts_text"], perspectives=row["perspectives_text"],
        community=row["community_text"], visual_blocks=row.get("visual_blocks") or None,
        evidence=_picked(models.Evidence, evidence) if evidence else None,
        web_sources=[
            {"label": str(item.get("label") or ""), "url": str(item["url"])}
            for item in row["web_sources"] if item.get("url")])


def _json_object(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw or "null")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _path_id(request: web.Request) -> int:
    raw = request.match_info["event_id"]
    if not raw.isdigit():
        raise ApiError(400, "INVALID_PAYLOAD", "event_id must be a number")
    return int(raw)


class ArchiveRoutes:
    """Handlers over the stored archive; each returns one documented model."""

    def __init__(self, query_service: QueryService, catalog: CatalogRepo, raw_repo: RawRepo) -> None:
        self._query = query_service
        self._catalog = catalog
        self._raw_repo = raw_repo

    async def entries(self, request: web.Request) -> web.Response:
        """Entries in the order they were added."""
        query = parse_query(request, models.EntryQuery)
        filters = query.model_dump(exclude={"entity", "cursor", "limit"})
        rows = await self._query.list_entries(
            canonical_id=query.entity, before_id=query.cursor, limit=query.limit + 1, **filters)
        return reply(models.EntryPage(
            items=[models.IntelEntry.model_validate(public_entry(row)) for row in rows[: query.limit]],
            next_cursor=_next(rows, query.limit, "id")))

    async def digests(self, request: web.Request) -> web.Response:
        """Briefings, newest first."""
        query = parse_query(request, models.DigestQuery)
        rows = await self._catalog.digests(
            before=query.cursor, edition=query.edition, since_date=query.since_date, limit=query.limit + 1)
        return reply(models.IssuePage.model_validate({
            "items": [_picked(models.IssueSummary, row, **_issue_fields(row["uk_date"])) for row in rows[: query.limit]],
            "next_cursor": _next(rows, query.limit, "uk_date")}))

    async def digest(self, request: web.Request) -> web.Response:
        """One briefing with all of its stories."""
        issue_key = request.match_info["issue_key"]
        row = await self._query.get_latest_digest(uk_date=issue_key)
        if row is None:
            raise ApiError(404, "NOT_FOUND", "Digest not found")
        stories = await self._query.list_issue_stories(str(row["uk_date"]))
        return reply(models.Issue.model_validate(_picked(
            models.Issue, row, **_issue_fields(row["uk_date"]), stories=[_story(story) for story in stories])))

    async def stories(self, request: web.Request) -> web.Response:
        """Stories across briefings, newest first."""
        query = parse_query(request, models.StoryQuery)
        rows = await self._catalog.stories(
            before=query.cursor, topic=query.topic, storyline=query.storyline, since_date=query.since_date,
            limit=query.limit + 1)
        return reply(models.StoryPage.model_validate({
            "items": [_story(row) for row in rows[: query.limit]], "next_cursor": _next(rows, query.limit, "id")}))

    async def events(self, request: web.Request) -> web.Response:
        """Events that several reports may share, newest first."""
        query = parse_query(request, models.EventQuery)
        rows = await self._catalog.events(
            before=query.cursor, topic=query.topic, since_ms=query.since_ms, limit=query.limit + 1)
        return reply(models.EventPage.model_validate({
            "items": rows[: query.limit], "next_cursor": _next(rows, query.limit, "id")}))

    async def event(self, request: web.Request) -> web.Response:
        """One event with every report on it."""
        event_id = _path_id(request)
        rows = await self._catalog.events(before=event_id + 1, limit=1)
        if not rows or rows[0]["id"] != event_id:
            raise ApiError(404, "NOT_FOUND", "Event not found")
        return reply(models.EventDetail.model_validate({**rows[0], "entries": await self._catalog.event_entries(event_id)}))

    async def weekly_reviews(self, request: web.Request) -> web.Response:
        """Weekly reviews, newest first."""
        query = parse_query(request, models.WeeklyQuery)
        rows = await self._catalog.weekly_reviews(before=query.cursor, limit=query.limit + 1)
        return reply(models.WeeklyPage.model_validate({
            "items": [_picked(models.WeeklySummary, row) for row in rows[: query.limit]],
            "next_cursor": _next(rows, query.limit, "week_key")}))

    async def weekly(self, request: web.Request) -> web.Response:
        """One weekly review."""
        row = await self._query.digest_repo.get_weekly_review(request.match_info["week_key"])
        if row is None:
            raise ApiError(404, "NOT_FOUND", "Weekly review not found")
        return reply(models.WeeklyDetail.model_validate(
            _picked(models.WeeklyDetail, row, review=_json_object(row.get("review_json")))))

    async def sources(self, _request: web.Request) -> web.Response:
        """Health of every source that was fetched at least once."""
        records = await self._raw_repo.list_health()
        return reply(models.SourceHealthList.model_validate({
            "items": [_picked(models.SourceHealth, record.model_dump()) for record in records]}))

    async def usage(self, request: web.Request) -> web.Response:
        """Model calls and tokens per day, stage and model."""
        days = parse_query(request, models.UsageQuery).days
        since = ms_to_uk_date(now_utc_ms() - (days - 1) * _DAY_MS)
        rows = await self._catalog.usage(since)
        return reply(models.UsageReport.model_validate({
            "since_date": since,
            "items": [_picked(models.UsageRow, row, date=row["uk_date"], model=row["model_name"]) for row in rows]}))
