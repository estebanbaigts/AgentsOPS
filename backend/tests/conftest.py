"""Shared fixtures. Database tests use the agentops_test database of the dev compose stack.

Passwords come from the same variables as deploy/dev/.env (the Makefile exports them).
"""

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from agentops_server.core.config import Settings
from agentops_server.db.database import Database

BACKEND_DIR = Path(__file__).resolve().parent.parent
DUMMY_URL = SecretStr("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")


def _url(role: str, password_var: str) -> str:
    password = os.environ.get(password_var)
    if not password:
        pytest.fail(f"{password_var} is not set: start deploy/dev and run tests through make")
    host = os.environ.get("AGENTOPS_TEST_DB_HOST", "127.0.0.1")
    port = os.environ.get("AGENTOPS_TEST_DB_PORT", "5432")
    return f"postgresql+asyncpg://{role}:{password}@{host}:{port}/agentops_test"


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    return Settings(
        database_url=SecretStr(_url("agentops_app", "AGENTOPS_APP_DB_PASSWORD")),
        database_auth_url=SecretStr(_url("agentops_auth", "AGENTOPS_AUTH_DB_PASSWORD")),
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
    """Migrator connection (bypasses RLS) for test setup; tenant data is wiped afterwards."""
    async with migrator_engine.connect() as connection:
        yield connection
        await connection.rollback()
        await connection.execute(text("TRUNCATE users, audit_logs, tenants CASCADE"))
        await connection.commit()
