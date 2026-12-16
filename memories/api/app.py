"""FastAPI application: the photo API under /memories/v1.

Every route except /health and /auth/login needs `Authorization: Token <seafile token>`
and only ever returns the caller's own data.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ..crypto import MissingSecretKey
from . import requestlog, routes_admin, routes_ai, routes_auth, routes_cleanup, routes_files, routes_media, routes_music, routes_stories

log = logging.getLogger(__name__)
PREFIX = "/memories/v1"


def create_app() -> FastAPI:
    app = FastAPI(
        title="Seafile AI Photos - Memories service",
        version="1.0.0",
        docs_url=f"{PREFIX}/docs",
        openapi_url=f"{PREFIX}/openapi.json",
        redoc_url=None,
    )
    for module in (routes_auth, routes_media, routes_ai, routes_stories, routes_files, routes_cleanup, routes_music, routes_admin):
        app.include_router(module.router, prefix=PREFIX)
    app.include_router(routes_auth.health_router)
    app.include_router(routes_admin.page_router)
    app.include_router(routes_auth.health_router, prefix=PREFIX)
    requestlog.install(app)

    @app.exception_handler(MissingSecretKey)
    def _no_key(_request, _exc):  # pragma: no cover - configuration error
        return JSONResponse({"detail": "server misconfigured: MEMORIES_SECRET_KEY is not set"}, status_code=500)

    return app


app = create_app()
