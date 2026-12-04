from httpx import ASGITransport, AsyncClient

from agentops_server.core.config import Settings
from agentops_server.db.database import Database
from agentops_server.main import create_app


async def test_readyz_ok_with_database(test_settings: Settings, database: Database) -> None:
    transport = ASGITransport(app=create_app(test_settings))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
