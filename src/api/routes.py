"""Every endpoint with its parameters and response: the router and docs/openapi.json both come from here (L5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from src.api import models
from src.common.schemas import IngestItemRequest


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One operation. ``handler`` names the group of handlers and the method in it."""

    method: str
    path: str
    handler: str
    summary: str
    replies: dict[int, type[BaseModel]]
    query: type[models.Query] | None = None
    body: type[BaseModel] | None = None
    errors: tuple[int, ...] = ()


def _get(path: str, handler: str, summary: str, model: type[BaseModel], **extra: Any) -> Endpoint:
    return Endpoint("GET", f"/api/v1{path}", handler, summary, {200: model}, **extra)


class IngestBatchRequest(BaseModel):
    """Up to 50 texts."""

    items: list[IngestItemRequest]


ENDPOINTS = (
    Endpoint(
        "POST", "/api/v1/ingest", "ingest.ingest", "Add one text to the archive",
        {202: models.IngestCreated, 200: models.IngestDuplicate}, body=IngestItemRequest, errors=(400, 413, 429)),
    Endpoint(
        "POST", "/api/v1/ingest/batch", "ingest.batch", "Add up to 50 texts",
        {202: models.BatchReply, 200: models.BatchReply}, body=IngestBatchRequest, errors=(400, 413, 429)),
    _get("/intel", "query.intel", "Search entries by relevance or publication time", models.IntelPage,
         query=models.IntelQuery, errors=(400,)),
    _get("/entries", "archive.entries", "Entries in the order they were added", models.EntryPage,
         query=models.EntryQuery, errors=(400,)),
    _get("/entities/{canonical_id}/timeline", "query.timeline", "What was reported about one entity", models.Timeline,
         query=models.TimelineQuery, errors=(400, 404)),
    _get("/digests/latest", "query.latest_digest", "The newest briefing, or one of a given day", models.LatestDigest,
         query=models.LatestDigestQuery, errors=(400, 404)),
    _get("/digests", "archive.digests", "Briefings, newest first", models.IssuePage, query=models.DigestQuery, errors=(400,)),
    _get("/digests/{issue_key}", "archive.digest", "One briefing with all of its stories", models.Issue, errors=(404,)),
    _get("/stories", "archive.stories", "Stories across briefings, newest first", models.StoryPage,
         query=models.StoryQuery, errors=(400,)),
    _get("/events", "archive.events", "Events, newest first", models.EventPage, query=models.EventQuery, errors=(400,)),
    _get("/events/{event_id}", "archive.event", "One event with every report on it", models.EventDetail, errors=(400, 404)),
    _get("/weekly", "archive.weekly_reviews", "Weekly reviews, newest first", models.WeeklyPage,
         query=models.WeeklyQuery, errors=(400,)),
    _get("/weekly/{week_key}", "archive.weekly", "One weekly review", models.WeeklyDetail, errors=(404,)),
    _get("/sources/health", "archive.sources", "Health of every source", models.SourceHealthList),
    _get("/usage", "archive.usage", "Model calls and tokens per day, stage and model", models.UsageReport,
         query=models.UsageQuery, errors=(400,)),
    Endpoint(
        "GET", "/api/v1/health", "query.health", "Liveness; needs no token", {200: models.Health, 503: models.Health}),
)
