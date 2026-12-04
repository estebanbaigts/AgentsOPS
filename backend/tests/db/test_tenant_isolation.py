"""RLS behaviour of the tenant-scoped session (security review gate 4 groundwork)."""

from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.db.rls import tenant_rls_statements


async def _create_tenant(admin: AsyncConnection, slug: str) -> UUID:
    tenant_id = uuid7()
    await admin.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (:id, :name, :slug)"),
        {"id": tenant_id, "name": slug.title(), "slug": slug},
    )
    await admin.commit()
    return tenant_id


@pytest.fixture
async def two_tenants(admin: AsyncConnection) -> tuple[UUID, UUID]:
    return await _create_tenant(admin, "acme"), await _create_tenant(admin, "globex")


async def test_app_role_without_tenant_sees_nothing(
    database: Database, two_tenants: tuple[UUID, UUID]
) -> None:
    async with database.app_engine.connect() as connection:
        count = await connection.scalar(text("SELECT count(*) FROM tenants"))
    assert count == 0


async def test_tenant_session_sees_only_its_tenant(
    database: Database, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, globex = two_tenants
    async with database.tenant_session(acme) as session:
        rows = (await session.execute(text("SELECT id FROM tenants"))).scalars().all()
        other = await session.scalar(text("SELECT id FROM tenants WHERE id = :id"), {"id": globex})
    assert rows == [acme]
    assert other is None


async def test_scope_survives_commit(database: Database, two_tenants: tuple[UUID, UUID]) -> None:
    acme, _ = two_tenants
    async with database.tenant_session(acme) as session:
        await session.execute(
            text("UPDATE tenants SET name = 'Acme 1' WHERE id = :id"), {"id": acme}
        )
        await session.commit()
        # A second transaction on the same session must still be scoped.
        names = (await session.execute(text("SELECT name FROM tenants"))).scalars().all()
        setting = await session.scalar(text("SELECT current_setting('app.tenant_id', true)"))
    assert names == ["Acme 1"]
    assert setting == str(acme)


async def test_cannot_update_other_tenant(
    database: Database, admin: AsyncConnection, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, globex = two_tenants
    async with database.tenant_session(acme) as session:
        result = await session.execute(
            text("UPDATE tenants SET name = 'pwned' WHERE id = :id"), {"id": globex}
        )
        await session.commit()
    assert result.rowcount == 0  # type: ignore[attr-defined]
    name = await admin.scalar(text("SELECT name FROM tenants WHERE id = :id"), {"id": globex})
    assert name == "Globex"


async def test_app_role_cannot_insert_or_delete_tenants(
    database: Database, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, _ = two_tenants
    for statement in (
        "INSERT INTO tenants (id, name, slug) VALUES (gen_random_uuid(), 'x', 'xyz')",
        "DELETE FROM tenants",
    ):
        async with database.tenant_session(acme) as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text(statement))


async def test_session_level_setting_is_reset_on_return(
    database: Database, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, _ = two_tenants
    async with database.app_engine.connect() as connection:
        await connection.execute(
            text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(acme)}
        )
        await connection.commit()
    async with database.app_engine.connect() as connection:
        count = await connection.scalar(text("SELECT count(*) FROM tenants"))
    assert count == 0


async def test_auth_role_column_grants(database: Database, two_tenants: tuple[UUID, UUID]) -> None:
    async with database.auth_session() as session:
        ids = (await session.execute(text("SELECT id FROM tenants"))).scalars().all()
        assert len(ids) == 2
    async with database.auth_session() as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT redaction_config FROM tenants"))


async def test_rls_helper_blocks_cross_tenant_writes(
    database: Database, admin: AsyncConnection, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, globex = two_tenants
    await admin.execute(text("DROP TABLE IF EXISTS rls_probe"))
    await admin.execute(
        text("CREATE TABLE rls_probe (id serial PRIMARY KEY, tenant_id uuid NOT NULL)")
    )
    for statement in tenant_rls_statements("rls_probe"):
        await admin.execute(text(statement))
    await admin.execute(text("GRANT SELECT, INSERT ON rls_probe TO agentops_app"))
    await admin.execute(text("GRANT USAGE ON SEQUENCE rls_probe_id_seq TO agentops_app"))
    await admin.commit()
    try:
        async with database.tenant_session(acme) as session:
            await session.execute(
                text("INSERT INTO rls_probe (tenant_id) VALUES (:t)"), {"t": acme}
            )
            await session.commit()
            with pytest.raises(DBAPIError, match="row-level security"):
                await session.execute(
                    text("INSERT INTO rls_probe (tenant_id) VALUES (:t)"), {"t": globex}
                )
        async with database.tenant_session(globex) as session:
            assert await session.scalar(text("SELECT count(*) FROM rls_probe")) == 0
    finally:
        await admin.execute(text("DROP TABLE rls_probe"))
        await admin.commit()


def test_rls_helper_rejects_bad_identifiers() -> None:
    with pytest.raises(ValueError, match="invalid SQL identifier"):
        tenant_rls_statements("tenants; DROP TABLE users")


async def test_pool_reset_never_commits_pending_work(
    database: Database, admin: AsyncConnection, two_tenants: tuple[UUID, UUID]
) -> None:
    acme, _ = two_tenants
    async with database.app_engine.connect() as connection:
        await connection.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(acme)}
        )
        await connection.execute(text("UPDATE tenants SET name = 'uncommitted'"))
        # Leaving the block returns the connection with the transaction still open.
    name = await admin.scalar(text("SELECT name FROM tenants WHERE id = :id"), {"id": acme})
    assert name == "Acme"
