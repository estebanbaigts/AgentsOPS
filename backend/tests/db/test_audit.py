"""Audit rows written through the auth role (no SELECT) and the tenant scoped app role."""

from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.security.audit import AuditAction, record
from tests.conftest import FakeClock

FAKE_KEY = "sk-ant-api03-" + "A1b2C3d4E5" * 4


@pytest.fixture
async def tenant(admin: AsyncConnection) -> UUID:
    tenant_id = uuid7()
    await admin.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (:id, 'Acme', 'acme')"), {"id": tenant_id}
    )
    await admin.commit()
    return tenant_id


async def test_auth_role_writes_redacted_row_without_returning(
    database: Database, admin: AsyncConnection, clock: FakeClock
) -> None:
    user_id = uuid7()
    async with database.auth_session() as session:
        audit_id = await record(
            session,
            AuditAction.LOGIN_FAILED,
            created_at=clock(),
            tenant_id=None,
            target_type="user",
            target_id=user_id,
            ip="203.0.113.7",
            user_agent="u" * 600,
            details={"password": "hunter2hunter2", "reason": "bad", "note": FAKE_KEY},
        )
        await session.commit()

    row = (
        await admin.execute(text("SELECT * FROM audit_logs WHERE id = :id"), {"id": audit_id})
    ).one()
    assert row.tenant_id is None
    assert row.action == "auth.login.failed"
    assert row.target_type == "user"
    assert row.target_id == str(user_id)
    assert str(row.ip) == "203.0.113.7"
    assert row.user_agent == "u" * 512
    assert row.created_at == clock()
    assert row.details["reason"] == "bad"
    assert row.details["password"].startswith("[REDACTED")
    assert FAKE_KEY not in str(row.details)


async def test_row_shares_the_callers_transaction(
    database: Database, admin: AsyncConnection, clock: FakeClock
) -> None:
    async with database.auth_session() as session:
        audit_id = await record(session, AuditAction.LOGOUT, created_at=clock(), tenant_id=None)
        await session.rollback()
    count = await admin.scalar(
        text("SELECT count(*) FROM audit_logs WHERE id = :id"), {"id": audit_id}
    )
    assert count == 0


async def test_app_role_writes_own_tenant_only(
    database: Database, admin: AsyncConnection, clock: FakeClock, tenant: UUID
) -> None:
    async with database.tenant_session(tenant) as session:
        audit_id = await record(
            session,
            AuditAction.API_KEY_CREATED,
            created_at=clock(),
            tenant_id=tenant,
            actor_user_id=uuid7(),
            ip="testclient",
        )
        await session.commit()
    row = (
        await admin.execute(
            text("SELECT ip, details FROM audit_logs WHERE id = :id"), {"id": audit_id}
        )
    ).one()
    assert row.ip is None
    assert row.details == {}

    async with database.tenant_session(tenant) as session:
        with pytest.raises(DBAPIError, match="row-level security"):
            await record(session, AuditAction.API_KEY_REVOKED, created_at=clock(), tenant_id=None)
