"""Turns query strings into models and models into responses (L5)."""

from __future__ import annotations

from typing import TypeVar

from aiohttp import web
from pydantic import BaseModel, ValidationError

from src.api.auth import ApiError
from src.api.models import Query

TQuery = TypeVar("TQuery", bound=Query)


def parse_query(request: web.Request, model: type[TQuery]) -> TQuery:
    """Validate a query string; a bad value is a 400 that names the parameter."""
    given = {name: value for name, value in request.query.items() if name in model.model_fields and value.strip()}
    try:
        return model.model_validate(given)
    except ValidationError as exc:
        error = exc.errors(include_url=False)[0]
        name = ".".join(str(part) for part in error["loc"])
        raise ApiError(400, "INVALID_PAYLOAD", f"Query parameter '{name}': {error['msg']}") from exc


def reply(body: BaseModel, *, status: int = 200) -> web.Response:
    """Send a model as JSON."""
    return web.Response(text=body.model_dump_json(), status=status, content_type="application/json")
