from httpx import ASGITransport, AsyncClient

from agentops_server.core.config import Settings
from agentops_server.db.database import Database
from agentops_server.main import create_app
from tests.conftest import DOWN_REDIS_URL


async def test_readyz_ok_with_database_and_redis(client: AsyncClient) -> None:
    response = await client.get("/api/v1/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_readyz_reports_unreachable_redis(
    test_settings: Settings, database: Database
) -> None:
    app = create_app(test_settings.model_copy(update={"redis_url": DOWN_REDIS_URL}))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://t") as client:
            response = await client.get("/api/v1/readyz")
    finally:
        await app.state.redis.aclose()
        await app.state.db.dispose()
    assert response.status_code == 503
    assert response.json()["type"] == "https://agentops.dev/errors/not_ready"
    assert response.json()["title"] == "Redis unavailable"
