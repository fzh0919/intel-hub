"""Builds the OpenAPI description from the endpoint table and the models (L5)."""

from __future__ import annotations

import re
from typing import Any

from pydantic.json_schema import models_json_schema

from src.api.auth import resolve_required_scope
from src.api.models import ErrorReply
from src.api.routes import ENDPOINTS, Endpoint
from src.version import __version__

_REF = "#/components/schemas/{model}"
_MEANING = {
    200: "OK", 202: "Stored", 400: "Invalid request", 401: "Missing or invalid token", 403: "Token of the wrong kind",
    404: "Not found", 413: "Too large", 429: "Too many requests", 500: "Internal error", 503: "Database check failed"}


def _content(name: str) -> dict[str, Any]:
    return {"application/json": {"schema": {"$ref": _REF.format(model=name)}}}


def _parameters(endpoint: Endpoint) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in re.findall(r"{(\w+)}", endpoint.path)]
    for name, schema in (endpoint.query.model_json_schema()["properties"] if endpoint.query else {}).items():
        options = [option for option in schema.pop("anyOf", []) if option != {"type": "null"}]
        plain = {**(options[0] if options else {}), **{key: value for key, value in schema.items() if key != "title"}}
        if plain.get("default", 0) is None:
            del plain["default"]
        description = plain.pop("description", None)
        found.append({
            "name": name, "in": "query", "required": False, "schema": plain,
            **({"description": description} if description else {})})
    return found


def _operation(endpoint: Endpoint) -> dict[str, Any]:
    scope = resolve_required_scope(endpoint.path)
    errors = (*endpoint.errors, *(() if scope == "public" else (401, 403)), 500)
    responses = {str(status): {"description": _MEANING[status], "content": _content(model.__name__)}
                 for status, model in endpoint.replies.items()}
    responses |= {str(status): {"description": _MEANING[status], "content": _content(ErrorReply.__name__)} for status in errors}
    operation: dict[str, Any] = {
        "operationId": endpoint.handler.replace(".", "_"), "summary": endpoint.summary,
        "parameters": _parameters(endpoint), "responses": dict(sorted(responses.items())),
        "security": [] if scope == "public" else [{f"{scope}Token": []}]}
    if endpoint.body is not None:
        operation["requestBody"] = {"required": True, "content": _content(endpoint.body.__name__)}
    return operation


def build_openapi() -> dict[str, Any]:
    """Return the whole description as a JSON-compatible object."""
    used = {model for endpoint in ENDPOINTS for model in (*endpoint.replies.values(), endpoint.body) if model is not None}
    ordered = sorted(used | {ErrorReply}, key=lambda model: model.__name__)
    _, definitions = models_json_schema([(model, "validation") for model in ordered], ref_template=_REF)
    paths: dict[str, Any] = {}
    for endpoint in ENDPOINTS:
        paths.setdefault(endpoint.path, {})[endpoint.method.lower()] = _operation(endpoint)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Intel Hub internal API", "version": __version__,
            "description": "For the private network only. All times are UTC epoch milliseconds."},
        "paths": paths,
        "components": {
            "schemas": definitions["$defs"],
            "securitySchemes": {
                f"{scope}Token": {"type": "http", "scheme": "bearer", "description": f"INTEL_{scope.upper()}_TOKEN"}
                for scope in ("read", "ingest")}},
    }
