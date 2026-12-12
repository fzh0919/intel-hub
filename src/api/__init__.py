"""Internal HTTP API package (L5)."""

from src.api.app import ApiServer, build_api_app
from src.api.auth import (
    ApiError,
    IngestRateGuard,
    TokenAuthenticator,
    create_auth_middleware,
    create_error_middleware,
    json_error,
    parse_json_body,
)

__all__ = [
    "ApiError",
    "ApiServer",
    "IngestRateGuard",
    "TokenAuthenticator",
    "build_api_app",
    "create_auth_middleware",
    "create_error_middleware",
    "json_error",
    "parse_json_body",
]
