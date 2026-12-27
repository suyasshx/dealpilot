"""FastAPI application factory."""

import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from dealpilot.api.health import router as health_router
from dealpilot.core.config import Settings, get_settings
from dealpilot.core.db import make_engine, make_sessionmaker
from dealpilot.core.logging import configure_logging, correlation_id_var, new_correlation_id
from dealpilot.hubspot.routes import router as hubspot_router
from dealpilot.ingestion.routes import router as webhooks_router
from dealpilot.slack.client import SlackClient, build_slack_client
from dealpilot.slack.routes import router as slack_router
from dealpilot.web.api import router as json_api_router
from dealpilot.web.pages import add_pages

log = logging.getLogger("dealpilot.http")

CORRELATION_HEADER = "X-Correlation-Id"
_VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# On every answer, so that no route can forget them. What we send is about customers: no browser
# or proxy keeps a copy, no other site can frame it, and links out don't say where they were.
SAFETY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


def create_app(settings: Settings | None = None, slack: SlackClient | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="DealPilot", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.slack = slack or build_slack_client(settings)

    @app.middleware("http")
    async def correlation_and_access_log(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Reuse the caller's ID if it looks sane (lets a sender trace its own request),
        # otherwise start a new one. Everything downstream logs with it.
        incoming = request.headers.get(CORRELATION_HEADER, "")
        cid = incoming if _VALID_CORRELATION_ID.match(incoming) else new_correlation_id()
        token = correlation_id_var.set(cid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
            response.headers[CORRELATION_HEADER] = cid
            for name, value in SAFETY_HEADERS.items():
                response.headers.setdefault(name, value)
            log.info(
                "%s %s %s",
                request.method,
                request.url.path,
                response.status_code,
                extra={"duration_ms": round((time.perf_counter() - started) * 1000, 1)},
            )
            return response
        finally:
            correlation_id_var.reset(token)

    app.include_router(health_router)
    app.include_router(webhooks_router)
    app.include_router(slack_router)
    app.include_router(hubspot_router)
    app.include_router(json_api_router)
    add_pages(app)
    return app
