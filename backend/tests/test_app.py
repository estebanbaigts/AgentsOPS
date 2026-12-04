from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from agentops_server.core.config import Settings
from agentops_server.core.errors import NotFoundError
from agentops_server.main import create_app
from tests.conftest import DUMMY_URL


class _Payload(BaseModel):
    count: int


def _app() -> FastAPI:
    app = create_app(
        Settings(max_body_bytes=2048, database_url=DUMMY_URL, database_auth_url=DUMMY_URL)
    )

    @app.post("/test/echo")
    async def echo(payload: _Payload) -> dict[str, int]:
        return {"count": payload.count}

    @app.get("/test/missing")
    async def missing() -> None:
        raise NotFoundError

    @app.get("/test/crash")
    async def crash() -> None:
        raise RuntimeError("secret internals sk-should-not-leak")

    return app


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=_app(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def test_healthz(client: AsyncClient) -> None:
    response = await client.get("/api/v1/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_request_id_generated_and_echoed(client: AsyncClient) -> None:
    generated = await client.get("/api/v1/healthz")
    assert len(generated.headers["x-request-id"]) == 32

    echoed = await client.get("/api/v1/healthz", headers={"x-request-id": "req-12345678"})
    assert echoed.headers["x-request-id"] == "req-12345678"


async def test_malformed_request_id_is_replaced(client: AsyncClient) -> None:
    response = await client.get("/api/v1/healthz", headers={"x-request-id": "bad id\n"})
    assert response.headers["x-request-id"] != "bad id\n"
    assert len(response.headers["x-request-id"]) == 32


async def test_app_error_renders_problem_json(client: AsyncClient) -> None:
    response = await client.get("/test/missing")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "https://agentops.dev/errors/not_found"
    assert body["instance"] == "/test/missing"
    assert body["request_id"] == response.headers["x-request-id"]


async def test_validation_error_does_not_echo_input(client: AsyncClient) -> None:
    secret = "sk-ant-api03-thisisasecretvalue"
    response = await client.post("/test/echo", json={"count": secret})
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json()["errors"][0]["loc"] == ["body", "count"]


async def test_unhandled_error_is_generic(client: AsyncClient) -> None:
    response = await client.get("/test/crash")
    assert response.status_code == 500
    assert "sk-should-not-leak" not in response.text
    assert response.json()["title"] == "Internal server error"


async def test_unknown_route_is_problem_json(client: AsyncClient) -> None:
    response = await client.get("/nope")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"


async def test_body_over_limit_rejected_by_content_length(client: AsyncClient) -> None:
    response = await client.post("/test/echo", content=b"x" * 4096)
    assert response.status_code == 413
    assert response.json()["type"] == "https://agentops.dev/errors/payload_too_large"


async def test_streamed_body_over_limit_rejected(client: AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"x" * 1024

    response = await client.post("/test/echo", content=chunks())
    assert response.status_code == 413


async def test_readyz_reports_unavailable_database(client: AsyncClient) -> None:
    response = await client.get("/api/v1/readyz")
    assert response.status_code == 503
    assert response.json()["type"] == "https://agentops.dev/errors/not_ready"
    assert "nobody" not in response.text
