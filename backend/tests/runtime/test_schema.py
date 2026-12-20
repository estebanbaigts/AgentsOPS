"""Migration 0007: workflows under forced RLS, insert only grants, CHECKs and the executions FK."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from agentops_server.core.clock import utc_now
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.modules.runtime.quotas import usage
from tests.conftest import BACKEND_DIR, insert_workflow

APP_FORBIDDEN = [
    "UPDATE workflows SET name = 'x'",
    "UPDATE workflows SET definition = '{}'",
    "DELETE FROM workflows",
    "TRUNCATE workflows",
]
RUNTIME_EXECUTION = text(
    "INSERT INTO executions (id, tenant_id, agent_id, workflow_id, trace_id, origin, status)"
    " VALUES (gen_random_uuid(), :t, :a, :w, :trace, 'runtime', 'PENDING')"
)
AUTH_FORBIDDEN = [
    "SELECT count(*) FROM workflows",
    "INSERT INTO workflows (id) VALUES (gen_random_uuid())",
    "UPDATE workflows SET name = 'x'",
    "DELETE FROM workflows",
]


async def _tenant(admin: AsyncConnection, slug: str) -> tuple[UUID, UUID]:
    tenant_id, agent_id = uuid7(), uuid7()
    await admin.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (:id, :s, :s)"),
        {"id": tenant_id, "s": slug},
    )
    await admin.execute(
        text(
            "INSERT INTO agents (id, tenant_id, name, source, status)"
            " VALUES (:id, :t, 'a', 'ui', 'active')"
        ),
        {"id": agent_id, "t": tenant_id},
    )
    return tenant_id, agent_id


async def _rejected(factory: Callable[[], AsyncSession], sql: str) -> None:
    async with factory() as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text(sql))


@pytest.mark.parametrize("sql", APP_FORBIDDEN)
async def test_app_role_forbidden(database: Database, sql: str) -> None:
    await _rejected(lambda: database.tenant_session(uuid7()), sql)


@pytest.mark.parametrize("sql", AUTH_FORBIDDEN)
async def test_auth_role_forbidden(database: Database, sql: str) -> None:
    await _rejected(database.auth_session, sql)


async def test_rls_forced_and_scoped(admin: AsyncConnection, database: Database) -> None:
    forced = await admin.scalar(
        text(
            "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class"
            " WHERE relname = 'workflows'"
        )
    )
    assert forced is True
    acme, acme_agent = await _tenant(admin, "acme")
    globex, globex_agent = await _tenant(admin, "globex")
    mine = await insert_workflow(admin, acme, acme_agent)
    await insert_workflow(admin, globex, globex_agent)
    await admin.commit()
    async with database.tenant_session(acme) as session:
        assert (await session.execute(text("SELECT id FROM workflows"))).scalars().all() == [mine]
        with pytest.raises(DBAPIError, match="row-level security"):
            await session.execute(
                text(
                    "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
                    " VALUES (gen_random_uuid(), :t, :a, 'x', 1, '{}')"
                ),
                {"t": globex, "a": globex_agent},
            )


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"version": 0}, "workflows_version_positive"),
        ({"name": ""}, "workflows_name_length"),
        ({"name": "x" * 101}, "workflows_name_length"),
        ({"name": "tab\there"}, "workflows_name_printable"),
        ({"name": "bidi\u202e"}, "workflows_name_printable"),
        ({"definition": "[]"}, "workflows_definition_object"),
        ({"definition": '{"pad": "' + "x" * 65536 + '"}'}, "workflows_definition_size"),
        ({"agent_id": uuid7()}, "workflows_agent_fkey"),
    ],
)
async def test_checks(admin: AsyncConnection, overrides: dict[str, Any], constraint: str) -> None:
    tenant_id, agent_id = await _tenant(admin, "acme")
    values = {"t": tenant_id, "agent_id": agent_id, "name": "w", "version": 1, "definition": "{}"}
    with pytest.raises(IntegrityError, match=constraint):
        await admin.execute(
            text(
                "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
                " VALUES (gen_random_uuid(), :t, :agent_id, :name, :version,"
                " CAST(:definition AS jsonb))"
            ),
            values | overrides,
        )


async def test_versions_unique(admin: AsyncConnection) -> None:
    tenant_id, agent_id = await _tenant(admin, "acme")
    sql = text(
        "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
        " VALUES (gen_random_uuid(), :t, :a, 'w', 1, '{}')"
    )
    await admin.execute(sql, {"t": tenant_id, "a": agent_id})
    with pytest.raises(IntegrityError, match="workflows_tenant_agent_name_version"):
        await admin.execute(sql, {"t": tenant_id, "a": agent_id})


@pytest.mark.parametrize("cross_tenant", [False, True])
async def test_executions_workflow_fkey(admin: AsyncConnection, cross_tenant: bool) -> None:
    acme, acme_agent = await _tenant(admin, "acme")
    globex, globex_agent = await _tenant(admin, "globex")
    foreign = await insert_workflow(admin, globex, globex_agent)
    await admin.execute(
        RUNTIME_EXECUTION,
        {
            "t": acme,
            "a": acme_agent,
            "w": await insert_workflow(admin, acme, acme_agent),
            "trace": uuid7().hex,
        },
    )
    with pytest.raises(IntegrityError, match="executions_workflow_fkey"):
        await admin.execute(
            RUNTIME_EXECUTION,
            {
                "t": acme,
                "a": acme_agent,
                "w": foreign if cross_tenant else uuid7(),
                "trace": uuid7().hex,
            },
        )


async def _has_workflows(engine: AsyncEngine) -> bool:
    async with engine.connect() as connection:
        found = await connection.scalar(text("SELECT to_regclass('public.workflows') IS NOT NULL"))
        fkey = await connection.scalar(
            text("SELECT count(*) FROM pg_constraint WHERE conname = 'executions_workflow_fkey'")
        )
    assert bool(found) == bool(fkey)
    return bool(found)


async def test_migration_0007_downgrades_and_upgrades(
    migrator_url: str, migrator_engine: AsyncEngine, database: Database, admin: AsyncConnection
) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.attributes["url"] = migrator_url
    # A runtime execution must not leave an orphan workflow_id that blocks the re-upgrade.
    tenant_id, agent_id = await _tenant(admin, "acme")
    await admin.execute(
        RUNTIME_EXECUTION,
        {
            "t": tenant_id,
            "a": agent_id,
            "w": await insert_workflow(admin, tenant_id, agent_id),
            "trace": uuid7().hex,
        },
    )
    await admin.commit()
    try:
        await asyncio.to_thread(command.downgrade, config, "0006")
        assert not await _has_workflows(migrator_engine)
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
        await migrator_engine.dispose()
        await database.app_engine.dispose()
        await database.auth_engine.dispose()
    assert await _has_workflows(migrator_engine)


async def test_quota_usage_reads_the_runtime_index(database: Database) -> None:
    # Migration 0008: the daily quota query must not scan the tenant's sdk executions.
    tenant_id = uuid7()
    async with database.tenant_session(tenant_id) as session:
        connection = await session.connection()
        statements: list[tuple[str, Any]] = []

        def record(*args: Any) -> None:
            statements.append((args[2], args[3]))

        event.listen(connection.sync_connection, "before_cursor_execute", record)
        await usage(session, tenant_id, utc_now())
        event.remove(connection.sync_connection, "before_cursor_execute", record)
        statement, parameters = statements[-1]
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            (await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)).scalars()
        )
    assert "executions_runtime_ended" in plan
