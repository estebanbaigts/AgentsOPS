"""Shared fixtures. Database and Redis tests use the dev compose stack.

Passwords come from the same variables as deploy/dev/.env (the Makefile exports them).
AGENTOPS_TEST_DB_NAME and AGENTOPS_TEST_REDIS_DB let several runs work in parallel.
"""

import asyncio
import base64
import os
import secrets
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from agentops_server.core.clock import utc_now
from agentops_server.core.config import Settings
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.main import create_app

BACKEND_DIR = Path(__file__).resolve().parent.parent
DUMMY_URL = SecretStr("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")
# Nothing listens on port 1, so every command fails with a connection error.
DOWN_REDIS_URL = SecretStr("redis://127.0.0.1:1/0")
TEST_SECRETS: dict[str, Any] = {
    "jwt_secret": SecretStr(secrets.token_urlsafe(32)),
    "api_key_peppers": {1: SecretStr(secrets.token_urlsafe(32))},
    "master_key": SecretStr(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()),
    "master_key_id": "test-master",
}


def offline_settings(**overrides: Any) -> Settings:
    """Settings whose database and Redis are unreachable, for tests that need neither."""
    values: dict[str, Any] = {
        "database_url": DUMMY_URL,
        "database_auth_url": DUMMY_URL,
        "redis_url": DOWN_REDIS_URL,
        **TEST_SECRETS,
    }
    return Settings(**(values | overrides))


class FakeClock:
    """Controllable clock for create_app and services; starts at the current whole second."""

    def __init__(self) -> None:
        self.now = utc_now().replace(microsecond=0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _url(role: str, password_var: str) -> str:
    password = os.environ.get(password_var)
    if not password:
        pytest.fail(f"{password_var} is not set: start deploy/dev and run tests through make")
    host = os.environ.get("AGENTOPS_TEST_DB_HOST", "127.0.0.1")
    port = os.environ.get("AGENTOPS_TEST_DB_PORT", "5432")
    name = os.environ.get("AGENTOPS_TEST_DB_NAME", "agentops_test")
    return f"postgresql+asyncpg://{role}:{password}@{host}:{port}/{name}"


def _redis_url() -> str:
    password = os.environ.get("AGENTOPS_REDIS_PASSWORD")
    if not password:
        pytest.fail("AGENTOPS_REDIS_PASSWORD is not set: start deploy/dev and run tests via make")
    host = os.environ.get("AGENTOPS_TEST_REDIS_HOST", "127.0.0.1")
    db = os.environ.get("AGENTOPS_TEST_REDIS_DB", "0")
    return f"redis://:{quote(password, safe='')}@{host}:6379/{db}"


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    return Settings(
        database_url=SecretStr(_url("agentops_app", "AGENTOPS_APP_DB_PASSWORD")),
        database_auth_url=SecretStr(_url("agentops_auth", "AGENTOPS_AUTH_DB_PASSWORD")),
        redis_url=SecretStr(_redis_url()),
        **TEST_SECRETS,
    )


@pytest.fixture(scope="session")
def migrator_url() -> str:
    return _url("agentops_migrator", "AGENTOPS_MIGRATOR_DB_PASSWORD")


@pytest.fixture(scope="session")
def migrated(migrator_url: str) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.attributes["url"] = migrator_url
    # Exercise the downgrade path on every run, then build the schema from scratch.
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
async def database(test_settings: Settings, migrated: None) -> AsyncIterator[Database]:
    db = Database(test_settings)
    yield db
    await db.dispose()


@pytest.fixture(scope="session")
async def migrator_engine(migrator_url: str, migrated: None) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(migrator_url)
    yield engine
    await engine.dispose()


@pytest.fixture
async def admin(migrator_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Migrator connection (bypasses RLS) for test setup; data is wiped afterwards."""
    async with migrator_engine.connect() as connection:
        yield connection
        await connection.rollback()
        await connection.execute(text("TRUNCATE users, audit_logs, tenants CASCADE"))
        await connection.commit()


async def _delete_test_keys(client: Redis) -> None:
    # FLUSHDB is disabled on the server, so tests remove only the keys they own.
    async for key in client.scan_iter(match="ao:*", count=500):
        await client.delete(key)


@pytest.fixture
async def redis(test_settings: Settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(test_settings.redis_url.get_secret_value())
    await _delete_test_keys(client)
    yield client
    await _delete_test_keys(client)
    await client.aclose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def app(
    test_settings: Settings, database: Database, redis: Redis, clock: FakeClock
) -> AsyncIterator[FastAPI]:
    application = create_app(test_settings, clock=clock)
    yield application
    # ASGITransport does not run the lifespan, so close what create_app opened here.
    await application.state.redis.aclose()
    await application.state.db.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    # https so the client sends the Secure refresh cookie back.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as ac:
        yield ac


def new_client(app: FastAPI) -> AsyncClient:
    """A second client with its own cookie jar, for concurrent requests."""
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver")


PASSWORD = "correct horse battery staple"
REFRESH_HEADERS = {"X-AgentOps-Client": "web"}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def register_user(
    client: AsyncClient, email: str = "owner@example.com", tenant_name: str = "Acme"
) -> dict[str, Any]:
    """Registers through the API; returns the response data plus the refresh token."""
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": PASSWORD, "tenant_name": tenant_name},
    )
    assert response.status_code == 201, response.text
    return {**response.json()["data"], "refresh_token": response.cookies["agentops_refresh"]}


async def post_with_cookie(
    client: AsyncClient,
    path: str,
    refresh_token: str,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> Response:
    """Sends one specific refresh token, whatever the client's cookie jar holds."""
    client.cookies.clear()
    cookie = {"Cookie": f"agentops_refresh={refresh_token}"}
    return await client.post(path, headers={**cookie, **(headers or {})}, **kwargs)


async def wait_for_lock_waiter(admin: AsyncConnection, count: int = 1) -> None:
    """Returns once count sessions of the test database wait on a lock."""
    for _ in range(200):
        waiting = await admin.scalar(
            text(
                "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE NOT l.granted AND a.datname = current_database()"
            )
        )
        await admin.rollback()
        if waiting >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("no session ever waited on a lock")


async def insert_workflow(admin: AsyncConnection, tenant_id: object, agent_id: object) -> object:
    """A bare workflow row, for runtime executions that tests insert directly."""
    workflow_id = uuid7()
    await admin.execute(
        text(
            "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
            " VALUES (:id, :t, :a, :name, 1, '{}')"
        ),
        {"id": workflow_id, "t": tenant_id, "a": agent_id, "name": str(workflow_id)},
    )
    return workflow_id
