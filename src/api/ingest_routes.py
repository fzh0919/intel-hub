"""Write endpoints for edge/external pure-text ingestion (L5)."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web
from pydantic import ValidationError

from src.api.auth import ApiError, IngestRateGuard, parse_json_body
from src.common.schemas import IngestItemRequest
from src.common.text_norm import compute_content_hash
from src.common.url_norm import hash_canonical_url
from src.engine.dedup import DedupService

_SINGLE_MAX_BYTES = 2_097_152
_BATCH_MAX_BYTES = 12_582_912
_MAX_BATCH_ITEMS = 50


def _build_created_payload(raw_item_id: int, item: IngestItemRequest) -> dict[str, Any]:
    return {
        "status": "created",
        "raw_item_id": raw_item_id,
        "canonical_url_hash": hash_canonical_url(item.url),
        "content_hash": compute_content_hash(item.text),
    }


def _build_duplicate_payload(raw_item_id: int, matched_by: str | None) -> dict[str, Any]:
    return {
        "status": "duplicate",
        "raw_item_id": raw_item_id,
        "matched_by": matched_by or "unknown",
    }


async def _read_raw_json_object(request: web.Request, max_bytes: int) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > max_bytes:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Request body exceeds {max_bytes} byte limit")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.content.iter_chunked(65_536):
        total += len(chunk)
        if total > max_bytes:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Request body exceeds {max_bytes} byte limit")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise ApiError(400, "INVALID_PAYLOAD", "Request body cannot be empty")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(400, "INVALID_PAYLOAD", "Malformed JSON body") from exc
    if not isinstance(parsed, dict):
        raise ApiError(400, "INVALID_PAYLOAD", "JSON body must be an object")
    return parsed


def register_ingest_routes(
    router: web.UrlDispatcher,
    dedup_service: DedupService,
    rate_guard: IngestRateGuard,
) -> None:
    """Register POST /api/v1/ingest and POST /api/v1/ingest/batch handlers."""

    async def handle_ingest(request: web.Request) -> web.Response:
        rate_guard.check_or_raise()
        item = await parse_json_body(request, IngestItemRequest, max_bytes=_SINGLE_MAX_BYTES)
        try:
            status, raw_id, matched_by = await dedup_service.ingest_if_new(item)
        except ValueError as exc:
            raise ApiError(400, "INVALID_PAYLOAD", str(exc)) from exc
        if status == "created":
            return web.json_response(_build_created_payload(raw_id, item), status=202)
        return web.json_response(_build_duplicate_payload(raw_id, matched_by), status=200)

    async def handle_ingest_batch(request: web.Request) -> web.Response:
        rate_guard.check_or_raise()
        payload = await _read_raw_json_object(request, _BATCH_MAX_BYTES)
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise ApiError(400, "INVALID_PAYLOAD", "Field 'items' must be a non-empty list")
        if len(items) > _MAX_BATCH_ITEMS:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Batch exceeds {_MAX_BATCH_ITEMS} items")

        results: list[dict[str, Any]] = []
        any_created = False
        for idx, raw_item in enumerate(items):
            try:
                item = IngestItemRequest.model_validate(raw_item)
                status, raw_id, matched_by = await dedup_service.ingest_if_new(item)
            except (ValidationError, ValueError) as exc:
                msg = str(exc).splitlines()[0][:200]
                results.append({"index": idx, "status": "error", "error": msg})
                continue
            if status == "created":
                any_created = True
                results.append({"index": idx, **_build_created_payload(raw_id, item)})
            else:
                results.append({"index": idx, **_build_duplicate_payload(raw_id, matched_by)})

        return web.json_response({"results": results}, status=202 if any_created else 200)

    router.add_post("/api/v1/ingest", handle_ingest)
    router.add_post("/api/v1/ingest/batch", handle_ingest_batch)
