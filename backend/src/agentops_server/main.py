"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from agentops_server import __version__
from agentops_server.core.clock import Clock, utc_now
from agentops_server.core.config import Settings, get_settings
from agentops_server.core.errors import problem, register_error_handlers
from agentops_server.core.logging import configure_logging
from agentops_server.core.middleware import (
    AccessLogMiddleware,
    BodySizeLimitMiddleware,
    RequestIdMiddleware,
)
from agentops_server.db.database import Database
from agentops_server.modules.agents.router import router as agents_router
from agentops_server.modules.analytics.router import router as analytics_router
from agentops_server.modules.api_keys.router import router as api_keys_router
from agentops_server.modules.audit_logs.router import router as audit_logs_router
from agentops_server.modules.auth.router import router as auth_router
from agentops_server.modules.executions.router import router as executions_router
from agentops_server.modules.invitations.router import router as invitations_router
from agentops_server.modules.llm.registry import build_registry, close_registry
from agentops_server.modules.pricing.router import router as pricing_router
from agentops_server.modules.runtime.queue import close_producer
from agentops_server.modules.runtime.router import router as runtime_router
from agentops_server.modules.tenants.router import router as tenants_router
from agentops_server.security.rate_limit import PreAuthRateLimitMiddleware, RateLimiter

API_PREFIX = "/api/v1"
# A stalled Redis must not hold every rate limited request for long.
REDIS_TIMEOUT_SECONDS: Final = 2.0


def create_app(settings: Settings | None = None, clock: Clock = utc_now) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    database = Database(settings)
    redis = Redis.from_url(
        settings.redis_url.get_secret_value(),
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )
    rate_limiter = RateLimiter(redis, clock)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Fresh clients per startup: a closed httpx client cannot be reopened.
        llm_providers = build_registry(settings)
        app.state.llm_providers = llm_providers
        yield
        close_producer(app.state)
        await close_registry(llm_providers)
        await redis.aclose()
        await database.dispose()

    app = FastAPI(
        title="AgentOps API",
        version=__version__,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = database
    app.state.clock = clock
    app.state.redis = redis
    app.state.rate_limiter = rate_limiter
    register_error_handlers(app)

    # Starlette runs the last added middleware first: request ID wraps everything.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(PreAuthRateLimitMiddleware, limiter=rate_limiter)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)

    health = APIRouter(prefix=API_PREFIX, tags=["health"])

    @health.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @health.get("/readyz", response_model=None)
    async def readyz(request: Request) -> dict[str, str] | JSONResponse:
        try:
            await database.ping()
        except Exception:
            return problem(request, status=503, code="not_ready", title="Database unavailable")
        try:
            await redis.ping()
        except Exception:
            return problem(request, status=503, code="not_ready", title="Redis unavailable")
        return {"status": "ok"}

    app.include_router(health)
    app.include_router(auth_router, prefix=API_PREFIX)
    app.include_router(api_keys_router, prefix=API_PREFIX)
    app.include_router(tenants_router, prefix=API_PREFIX)
    app.include_router(invitations_router, prefix=API_PREFIX)
    app.include_router(audit_logs_router, prefix=API_PREFIX)
    app.include_router(agents_router, prefix=API_PREFIX)
    app.include_router(executions_router, prefix=API_PREFIX)
    app.include_router(pricing_router, prefix=API_PREFIX)
    app.include_router(analytics_router, prefix=API_PREFIX)
    app.include_router(runtime_router, prefix=API_PREFIX)
    return app
