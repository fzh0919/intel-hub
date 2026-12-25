"""aiohttp.web application factory and graceful lifecycle server (L5)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

from aiohttp import web

from src.api.auth import (
    IngestRateGuard,
    TokenAuthenticator,
    create_auth_middleware,
    create_error_middleware,
)
from src.api.archive_routes import ArchiveRoutes
from src.api.ingest_routes import IngestRoutes
from src.api.query_routes import DbHealthProtocol, QueryRoutes
from src.api.routes import ENDPOINTS
from src.engine.dedup import DedupService
from src.engine.query_service import QueryService
from src.storage.db.catalog_repo import CatalogRepo
from src.storage.db.raw_repo import RawRepo

logger = logging.getLogger(__name__)

_APP_CLIENT_MAX_BYTES = 12_582_912


def build_api_app(
    *,
    ingest_token: str,
    read_token: str,
    dedup_service: DedupService,
    query_service: QueryService,
    db: DbHealthProtocol,
    raw_repo: RawRepo,
    catalog: CatalogRepo,
    secrets: Iterable[str] = (),
    rate_guard: IngestRateGuard | None = None,
    started_mono: float | None = None,
    ops_notifier: Any = None,
) -> web.Application:
    """Build aiohttp.web Application wired with auth, error envelope, and /api/v1 routes."""
    authenticator = TokenAuthenticator(ingest_token, read_token)
    app = web.Application(
        client_max_size=_APP_CLIENT_MAX_BYTES,
        middlewares=[
            create_error_middleware(secrets=secrets, ops_notifier=ops_notifier),
            create_auth_middleware(authenticator),
        ],
    )
    groups: dict[str, Any] = {
        "ingest": IngestRoutes(dedup_service, rate_guard or IngestRateGuard()),
        "query": QueryRoutes(query_service, db, raw_repo, started_mono=started_mono),
        "archive": ArchiveRoutes(query_service, catalog, raw_repo),
    }
    for endpoint in ENDPOINTS:
        group, _, name = endpoint.handler.partition(".")
        app.router.add_route(endpoint.method, endpoint.path, getattr(groups[group], name))
    return app


class ApiServer:
    """Lifecycle wrapper around aiohttp AppRunner + TCPSite with bounded cleanup."""

    def __init__(
        self,
        app: web.Application,
        host: str = "0.0.0.0",
        port: int = 8100,
        *,
        shutdown_timeout: float = 5.0,
    ) -> None:
        self._app = app
        self.host = host
        self.port = port
        self._shutdown_timeout = shutdown_timeout
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> None:
        """Start listening on host:port."""
        if self._runner is not None:
            return
        runner = web.AppRunner(self._app, access_log=None, shutdown_timeout=self._shutdown_timeout)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        if runner.addresses:
            self.port = int(runner.addresses[0][1])
        self._runner = runner
        self._site = site
        logger.info("Internal HTTP API listening on %s:%s", self.host, self.port)

    async def close(self) -> None:
        """Stop accepting requests and drain active HTTP connections."""
        if self._runner is None:
            return
        runner = self._runner
        self._runner = None
        self._site = None
        try:
            await asyncio.wait_for(runner.cleanup(), timeout=self._shutdown_timeout + 1.0)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for aiohttp AppRunner cleanup")
