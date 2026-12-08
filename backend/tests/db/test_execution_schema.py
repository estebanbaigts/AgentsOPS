"""Migration 0005: tenant_data_keys, executions and spans, run as the real runtime roles."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.db.tables import executions, spans
from tests.conftest import BACKEND_DIR

NEW_TABLES = ("tenant_data_keys", "executions", "spans")
TRACE = "0123456789abcdef0123456789abcdef"
SPAN = "0123456789abcdef"


@dataclass(frozen=True)
class Pair:
    acme: UUID
    globex: UUID
    acme_agent: UUID
    globex_agent: UUID


@pytest.fixture
async def pair(admin: AsyncConnection) -> Pair:
    ids = Pair(*(uuid7() for _ in range(4)))
    for tenant, agent, slug in (
        (ids.acme, ids.acme_agent, "acme"),
        (ids.globex, ids.globex_agent, "globex"),
    ):
        await admin.execute(
            text("INSERT INTO tenants (id, name, slug) VALUES (:id, :s, :s)"),
            {"id": tenant, "s": slug},
        )
        await admin.execute(
            text(
                "INSERT INTO agents (id, tenant_id, name, source, status) "
                "VALUES (:id, :t, 'a', 'sdk', 'active')"
            ),
            {"id": agent, "t": tenant},
        )
    await admin.commit()
    return ids


def _execution(tenant: UUID, agent: UUID, **overrides: Any) -> dict[str, Any]:
    return {
        "id": uuid7(),
        "tenant_id": tenant,
        "agent_id": agent,
        "trace_id": TRACE,
        "origin": "sdk",
        "status": "RUNNING",
    } | overrides


def _span(tenant: UUID, execution_id: UUID, **overrides: Any) -> dict[str, Any]:
    return {
        "id": uuid7(),
        "tenant_id": tenant,
        "execution_id": execution_id,
        "span_id": SPAN,
        "kind": "llm_call",
        "name": "call",
        "status": "unset",
        "started_at": text("now()"),
    } | overrides


async def _public_tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        return {row.tablename for row in rows}


async def test_migration_0005_downgrades_and_upgrades(
    migrator_url: str, migrator_engine: AsyncEngine, database: Database
) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.attributes["url"] = migrator_url
    # Alembic's env.py runs its own event loop, so it gets a thread of its own.
    try:
        await asyncio.to_thread(command.downgrade, config, "0004")
        assert not set(NEW_TABLES) & await _public_tables(migrator_engine)
        assert "agents" in await _public_tables(migrator_engine)
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
        # Pooled connections may hold prepared statements on the dropped tables.
        await migrator_engine.dispose()
        await database.app_engine.dispose()
        await database.auth_engine.dispose()
    assert set(NEW_TABLES) <= await _public_tables(migrator_engine)


async def test_app_role_writes_and_deletes_its_executions_and_spans(
    database: Database, admin: AsyncConnection, pair: Pair
) -> None:
    execution = _execution(pair.acme, pair.acme_agent)
    async with database.tenant_session(pair.acme) as session:
        await session.execute(insert(executions).values(execution))
        await session.execute(insert(spans).values(_span(pair.acme, execution["id"])))
        await session.execute(
            text(
                "UPDATE executions SET status = 'COMPLETED', ended_at = now(), span_count = 1, "
                "cost_usd = 0.5, output_enc = 'x'::bytea WHERE id = :id"
            ),
            {"id": execution["id"]},
        )
        await session.execute(
            text("UPDATE spans SET status = 'ok', ended_at = now(), attributes = '{\"a\": 1}'")
        )
        await session.commit()
    async with database.tenant_session(pair.globex) as session:
        assert await session.scalar(text("SELECT count(*) FROM executions")) == 0
        assert await session.scalar(text("SELECT count(*) FROM spans")) == 0
        deleted = await session.execute(text("DELETE FROM executions"))
        await session.commit()
    assert deleted.rowcount == 0  # type: ignore[attr-defined]
    async with database.tenant_session(pair.acme) as session:
        assert await session.scalar(text("SELECT status FROM executions")) == "COMPLETED"
        await session.execute(text("DELETE FROM executions"))
        await session.commit()
    # The cascade removes the spans; the migrator sees every tenant.
    assert await admin.scalar(text("SELECT count(*) FROM spans")) == 0


async def test_rows_cannot_be_written_into_another_tenant(database: Database, pair: Pair) -> None:
    statements: list[Callable[[AsyncSession], Any]] = [
        lambda s: s.execute(insert(executions).values(_execution(pair.globex, pair.globex_agent))),
        lambda s: s.execute(
            text(
                "INSERT INTO tenant_data_keys (tenant_id, version, wrapped_key, master_key_id) "
                "VALUES (:t, 1, 'k'::bytea, 'm')"
            ),
            {"t": pair.globex},
        ),
    ]
    for statement in statements:
        async with database.tenant_session(pair.acme) as session:
            with pytest.raises(DBAPIError, match="row-level security"):
                await statement(session)


async def test_composite_keys_block_cross_tenant_references(database: Database, pair: Pair) -> None:
    async with database.tenant_session(pair.acme) as session:
        with pytest.raises(IntegrityError, match="executions_agent_fkey"):
            await session.execute(
                insert(executions).values(_execution(pair.acme, pair.globex_agent))
            )
    globex_execution = _execution(pair.globex, pair.globex_agent)
    async with database.tenant_session(pair.globex) as session:
        await session.execute(insert(executions).values(globex_execution))
        await session.commit()
    async with database.tenant_session(pair.acme) as session:
        with pytest.raises(IntegrityError, match="spans_execution_fkey"):
            await session.execute(insert(spans).values(_span(pair.acme, globex_execution["id"])))


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"origin": "runtime"}, "executions_runtime_workflow"),
        ({"workflow_id": uuid7()}, "executions_runtime_workflow"),
        ({"origin": "api"}, "executions_origin_valid"),
        ({"status": "DONE"}, "executions_status_valid"),
        ({"trace_id": TRACE.upper()}, "executions_trace_id_hex"),
        ({"metadata": []}, "executions_metadata_object"),
    ],
)
async def test_execution_checks(
    database: Database, pair: Pair, overrides: dict[str, Any], constraint: str
) -> None:
    async with database.tenant_session(pair.acme) as session:
        with pytest.raises(IntegrityError, match=constraint):
            await session.execute(
                insert(executions).values(_execution(pair.acme, pair.acme_agent, **overrides))
            )


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"span_id": "abc"}, "spans_span_id_hex"),
        ({"parent_span_id": "XYZXYZXYZXYZXYZX"}, "spans_parent_span_id_hex"),
        ({"kind": "thought"}, "spans_kind_valid"),
        ({"status": "done"}, "spans_status_valid"),
        ({"cost_source": "guess"}, "spans_cost_source_valid"),
        ({"attributes": "x"}, "spans_attributes_object"),
    ],
)
async def test_span_checks(
    database: Database, pair: Pair, overrides: dict[str, Any], constraint: str
) -> None:
    execution = _execution(pair.acme, pair.acme_agent)
    async with database.tenant_session(pair.acme) as session:
        await session.execute(insert(executions).values(execution))
        with pytest.raises(IntegrityError, match=constraint):
            await session.execute(
                insert(spans).values(_span(pair.acme, execution["id"], **overrides))
            )


async def test_trace_and_span_ids_are_unique_per_scope(database: Database, pair: Pair) -> None:
    first = _execution(pair.acme, pair.acme_agent)
    async with database.tenant_session(pair.acme) as session:
        await session.execute(insert(executions).values(first))
        await session.execute(insert(spans).values(_span(pair.acme, first["id"])))
        await session.commit()
        with pytest.raises(IntegrityError, match="spans_tenant_span"):
            await session.execute(insert(spans).values(_span(pair.acme, first["id"])))
        await session.rollback()
        with pytest.raises(IntegrityError, match="executions_tenant_trace"):
            await session.execute(insert(executions).values(_execution(pair.acme, pair.acme_agent)))
    # The same trace id in another tenant is a different execution.
    async with database.tenant_session(pair.globex) as session:
        await session.execute(insert(executions).values(_execution(pair.globex, pair.globex_agent)))
        await session.commit()


APP_FORBIDDEN = [
    "UPDATE tenant_data_keys SET retired_at = now()",
    "UPDATE tenant_data_keys SET wrapped_key = 'x'::bytea",
    "DELETE FROM tenant_data_keys",
    "TRUNCATE tenant_data_keys",
    "TRUNCATE executions",
    *(
        f"UPDATE executions SET {column} = {column}"  # noqa: S608
        for column in (
            "id",
            "tenant_id",
            "agent_id",
            "workflow_id",
            "trace_id",
            "origin",
            "name",
            "input_enc",
            "metadata",
            "created_at",
        )
    ),
    *(
        f"UPDATE spans SET {column} = {column}"  # noqa: S608
        for column in ("id", "tenant_id", "execution_id", "span_id", "created_at")
    ),
]
AUTH_FORBIDDEN = [
    f"{verb} {table}"
    for table in NEW_TABLES
    for verb in ("SELECT count(*) FROM", "DELETE FROM", "TRUNCATE")
] + [
    "INSERT INTO tenant_data_keys (tenant_id) VALUES (gen_random_uuid())",
    "INSERT INTO executions (id) VALUES (gen_random_uuid())",
    "INSERT INTO spans (id) VALUES (gen_random_uuid())",
    "UPDATE executions SET status = 'FAILED'",
    "UPDATE spans SET status = 'ok'",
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
