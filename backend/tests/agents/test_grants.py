"""Grants on agents, run as the real runtime roles: no DELETE, no identity columns, no auth role."""

from collections.abc import Callable

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database

APP_FORBIDDEN = [
    "DELETE FROM agents",
    "UPDATE agents SET id = gen_random_uuid()",
    "UPDATE agents SET tenant_id = gen_random_uuid()",
    "UPDATE agents SET source = 'sdk'",
    "UPDATE agents SET created_at = now()",
]
AUTH_FORBIDDEN = [
    "SELECT id FROM agents",
    "INSERT INTO agents (id) VALUES (gen_random_uuid())",
    "UPDATE agents SET name = 'x'",
    "DELETE FROM agents",
]


async def _rejected(factory: Callable[[], AsyncSession], sql: str) -> None:
    async with factory() as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text(sql))


@pytest.mark.parametrize("sql", APP_FORBIDDEN)
async def test_app_role_forbidden(database: Database, sql: str) -> None:
    tenant_id = uuid7()
    await _rejected(lambda: database.tenant_session(tenant_id), sql)


@pytest.mark.parametrize("sql", AUTH_FORBIDDEN)
async def test_auth_role_forbidden(database: Database, sql: str) -> None:
    await _rejected(database.auth_session, sql)
