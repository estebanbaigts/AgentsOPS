"""The abandoned sdk execution reaper, against the database through the runtime roles."""

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from structlog.testing import capture_logs

from agentops_server.core.clock import utc_now
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.modules.executions import reaper
from tests.conftest import insert_workflow
from tests.executions.conftest import EXECUTIONS, start

TIMEOUT_MIN = 30
NOW = utc_now().replace(microsecond=0)
STALE = NOW - timedelta(minutes=TIMEOUT_MIN, seconds=1)


async def _tenant(admin: AsyncConnection, deleted: bool = False) -> tuple[UUID, UUID]:
    tenant_id, agent_id = uuid7(), uuid7()
    await admin.execute(
        text("INSERT INTO tenants (id, name, slug, deleted_at) VALUES (:id, :s, :s, :d)"),
        {"id": tenant_id, "s": f"t{tenant_id.hex}", "d": NOW if deleted else None},
    )
    await admin.execute(
        text(
            "INSERT INTO agents (id, tenant_id, name, source, status, config, created_at,"
            " updated_at) VALUES (:id, :t, 'a', 'sdk', 'active', '{}', :at, :at)"
        ),
        {"id": agent_id, "t": tenant_id, "at": NOW},
    )
    await admin.commit()
    return tenant_id, agent_id


async def _execution(
    admin: AsyncConnection,
    tenant: tuple[UUID, UUID],
    *,
    last_event_at: datetime | None = STALE,
    origin: str = "sdk",
    status: str = "RUNNING",
    started_at: datetime | None = None,
) -> UUID:
    execution_id = uuid7()
    await admin.execute(
        text(
            "INSERT INTO executions (id, tenant_id, agent_id, workflow_id, trace_id, origin,"
            " status, started_at, last_event_at, created_at)"
            " VALUES (:id, :t, :a, :w, :trace, :origin, :status, :started, :last, :at)"
        ),
        {
            "id": execution_id,
            "t": tenant[0],
            "a": tenant[1],
            "w": await insert_workflow(admin, *tenant) if origin == "runtime" else None,
            "trace": uuid7().hex,
            "origin": origin,
            "status": status,
            "started": started_at or NOW - timedelta(hours=1),
            "last": last_event_at,
            "at": NOW - timedelta(hours=1),
        },
    )
    await admin.commit()
    return execution_id


async def _rows(admin: AsyncConnection) -> dict[UUID, Any]:
    result = await admin.execute(
        text("SELECT id, status, error_type, ended_at, duration_ms, last_event_at FROM executions")
    )
    await admin.rollback()
    return {row.id: row for row in result}


async def _reap(database: Database) -> int:
    return await reaper.reap_abandoned(database, NOW, TIMEOUT_MIN)


async def test_fails_only_stale_running_sdk_executions(
    admin: AsyncConnection, database: Database
) -> None:
    tenant = await _tenant(admin)
    stale = await _execution(admin, tenant, started_at=STALE - timedelta(seconds=90))
    older = await _execution(admin, tenant, last_event_at=STALE - timedelta(days=1))
    # A client clock ahead of the server: the duration is clamped to zero.
    ahead = await _execution(admin, tenant, started_at=NOW + timedelta(hours=1))
    untouched = [
        await _execution(admin, tenant, last_event_at=NOW - timedelta(minutes=29)),
        await _execution(admin, tenant, last_event_at=None),
        await _execution(admin, tenant, origin="runtime"),
        await _execution(admin, tenant, origin="demo"),
        *[await _execution(admin, tenant, status=s) for s in ("PENDING", "COMPLETED", "CANCELLED")],
    ]
    before = await _rows(admin)

    with capture_logs() as logs:
        assert await _reap(database) == 3
    assert logs == [
        {
            "event": "executions_abandoned",
            "log_level": "info",
            "tenant_id": str(tenant[0]),
            "count": 3,
        }
    ]
    after = await _rows(admin)
    for execution_id in (stale, older, ahead):
        row = after[execution_id]
        assert (row.status, row.error_type) == ("FAILED", "abandoned")
        assert row.ended_at == row.last_event_at == before[execution_id].last_event_at
    assert after[stale].duration_ms == 90_000
    assert after[ahead].duration_ms == 0
    for execution_id in untouched:
        assert after[execution_id] == before[execution_id]

    assert await _reap(database) == 0
    assert await _rows(admin) == after


async def test_batches_and_round_cap(
    admin: AsyncConnection, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reaper, "BATCH", 2)
    monkeypatch.setattr(reaper, "MAX_ROUNDS", 3)
    tenant = await _tenant(admin)
    ids = [
        await _execution(admin, tenant, last_event_at=STALE - timedelta(minutes=minutes))
        for minutes in range(7, 0, -1)
    ]
    with capture_logs() as logs:
        assert await _reap(database) == 6
    assert logs[0] == {
        "event": "reaper_round_cap_hit",
        "log_level": "warning",
        "tenant_id": str(tenant[0]),
        "rounds": 3,
    }
    rows = await _rows(admin)
    # Oldest first, so the newest is the one left for the next run.
    assert [rows[i].status for i in ids] == ["FAILED"] * 6 + ["RUNNING"]
    with capture_logs() as logs:
        assert await _reap(database) == 1
    assert [log["event"] for log in logs] == ["executions_abandoned"]


async def test_skips_deleted_tenants(admin: AsyncConnection, database: Database) -> None:
    deleted = await _execution(admin, await _tenant(admin, deleted=True))
    assert await _reap(database) == 0
    assert (await _rows(admin))[deleted].status == "RUNNING"


async def test_one_tenant_failure_does_not_stop_the_others(
    admin: AsyncConnection, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, healthy = await _tenant(admin), await _tenant(admin)
    broken_row = await _execution(admin, broken)
    healthy_row = await _execution(admin, healthy)
    reap_batch = reaper._reap_batch

    async def failing(db: Database, tenant_id: UUID, cutoff: datetime) -> int:
        if tenant_id == broken[0]:
            raise ValueError("payload that must not be logged")
        return await reap_batch(db, tenant_id, cutoff)

    monkeypatch.setattr(reaper, "_reap_batch", failing)
    with capture_logs() as logs:
        assert await _reap(database) == 1
    failure = next(log for log in logs if log["event"] == "reaper_tenant_failed")
    assert failure == {
        "event": "reaper_tenant_failed",
        "log_level": "warning",
        "tenant_id": str(broken[0]),
        "error": "ValueError",
    }
    rows = await _rows(admin)
    assert (rows[broken_row].status, rows[healthy_row].status) == ("RUNNING", "FAILED")


async def test_loses_to_a_concurrent_span_batch(
    admin: AsyncConnection, database: Database, migrator_engine: AsyncEngine
) -> None:
    tenant = await _tenant(admin)
    execution_id = await _execution(admin, tenant)
    async with migrator_engine.connect() as writer:
        # A span batch holds the row lock and moves last_event_at, as ingestion does.
        await writer.execute(
            text("UPDATE executions SET last_event_at = :now WHERE id = :id"),
            {"now": NOW, "id": execution_id},
        )
        assert await asyncio.wait_for(_reap(database), timeout=10) == 0
        await writer.commit()
    assert await _reap(database) == 0
    row = (await _rows(admin))[execution_id]
    assert (row.status, row.error_type, row.ended_at) == ("RUNNING", None, None)


async def test_update_rechecks_the_predicates(
    admin: AsyncConnection, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await _tenant(admin)
    fresh = await _execution(admin, tenant, last_event_at=NOW)
    real = reaper._stale
    calls: list[datetime] = []

    def select_sees_it_stale(tenant_id: UUID, cutoff: datetime) -> Any:
        calls.append(cutoff)
        # Only the id select gets the late cutoff, so the UPDATE guard alone must refuse it.
        return real(tenant_id, NOW + timedelta(days=1) if len(calls) == 1 else cutoff)

    monkeypatch.setattr(reaper, "_stale", select_sees_it_stale)
    assert await _reap(database) == 0
    assert len(calls) == 2
    assert (await _rows(admin))[fresh].status == "RUNNING"


async def test_late_completion_after_reaping(
    client: AsyncClient,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
    database: Database,
) -> None:
    created = await start(client, ingest_key)
    await admin.execute(
        text("UPDATE executions SET last_event_at = :at WHERE id = :id"),
        {"at": STALE, "id": created["id"]},
    )
    await admin.commit()
    assert await _reap(database) == 1

    path = f"{EXECUTIONS}/{created['id']}/complete"
    same = await client.post(path, headers=ingest_key, json={"status": "FAILED"})
    assert same.status_code == 200, same.text
    assert same.json()["data"]["status"] == "FAILED"
    row = (await _rows(admin))[UUID(created["id"])]
    assert (row.status, row.error_type) == ("FAILED", "abandoned")
    other = await client.post(path, headers=ingest_key, json={"status": "COMPLETED"})
    assert other.status_code == 409
    assert other.json()["type"].endswith("/already_terminal")


async def test_skips_a_locked_row_without_waiting(
    admin: AsyncConnection, database: Database, migrator_engine: AsyncEngine
) -> None:
    tenant, other = await _tenant(admin), await _tenant(admin)
    busy, *rest = [
        await _execution(admin, tenant, last_event_at=STALE - timedelta(minutes=m))
        for m in range(4, 0, -1)
    ]
    other_row = await _execution(admin, other)
    async with migrator_engine.connect() as writer:
        # Ingestion or a completion holds the oldest row: it is left for the next run.
        await writer.execute(
            text("SELECT id FROM executions WHERE id = :id FOR UPDATE"), {"id": busy}
        )
        started = time.monotonic()
        with capture_logs() as logs:
            assert await asyncio.wait_for(_reap(database), timeout=10) == 4
        assert time.monotonic() - started < 2
        await writer.rollback()
    assert [log["event"] for log in logs] == ["executions_abandoned"] * 2
    rows = await _rows(admin)
    assert rows[busy].status == "RUNNING"
    assert [rows[i].status for i in [*rest, other_row]] == ["FAILED"] * 4


async def test_a_failed_round_keeps_the_earlier_count(
    admin: AsyncConnection, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reaper, "BATCH", 2)
    tenant = await _tenant(admin)
    ids = [
        await _execution(admin, tenant, last_event_at=STALE - timedelta(minutes=m))
        for m in range(4, 0, -1)
    ]
    reap_batch, calls = reaper._reap_batch, 0

    async def second_round_fails(db: Database, tenant_id: UUID, cutoff: datetime) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("payload that must not be logged")
        return await reap_batch(db, tenant_id, cutoff)

    monkeypatch.setattr(reaper, "_reap_batch", second_round_fails)
    with capture_logs() as logs:
        assert await _reap(database) == 2
    assert [(log["event"], log.get("count")) for log in logs] == [
        ("reaper_tenant_failed", None),
        ("executions_abandoned", 2),
    ]
    rows = await _rows(admin)
    assert [rows[i].status for i in ids] == ["FAILED"] * 2 + ["RUNNING"] * 2
