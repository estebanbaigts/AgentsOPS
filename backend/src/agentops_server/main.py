"""FastAPI application factory."""

from fastapi import APIRouter, FastAPI

from agentops_server import __version__
from agentops_server.core.config import Settings, get_settings
from agentops_server.core.errors import register_error_handlers
from agentops_server.core.middleware import BodySizeLimitMiddleware, RequestIdMiddleware

API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="AgentOps API",
        version=__version__,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    register_error_handlers(app)

    # Starlette runs the last added middleware first: request ID wraps everything.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestIdMiddleware)

    health = APIRouter(prefix=API_PREFIX, tags=["health"])

    @health.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(health)
    return app
