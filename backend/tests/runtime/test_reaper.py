"""The runtime reapers: lost enqueues sent again at most every 5 minutes, overdue runs failed."""

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from structlog.testing import capture_logs

from agentops_server.core.clock import utc_now
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.modules.executions import reaper as sdk_reaper
from agentops_server.modules.runtime import reaper
from agentops_server.modules.runtime.queue import RUN_WORKFLOW
from tests.runtime.runs import FakeProducer

NOW = utc_now().replace(microsecond=0)
DEADLINE_S = 60


@pytest.fixture
async def fake(admin: AsyncConnection) -> FakeProducer:
    return FakeProducer(asyncio.get_running_loop())


async def _tenant(admin: AsyncConnection, deleted: bool = False) -> tuple[UUID, UUID, UUID]:
    tenant_id, agent_id, workflow_id = uuid7(), uuid7(), uuid7()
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
    await admin.execute(
        text(
            "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
            " VALUES (:id, :t, :a, 'w', 1, CAST(:d AS jsonb))"
        ),
        {
            "id": workflow_id,
            "t": tenant_id,
            "a": agent_id,
            "d": json.dumps({"deadline_s": DEADLINE_S}),
        },
    )
    await admin.commit()
    return tenant_id, agent_id, workflow_id


async def _execution(
    admin: AsyncConnection,
    tenant: tuple[UUID, UUID, UUID],
    *,
    status: str,
    origin: str = "runtime",
    created_at: datetime = NOW - timedelta(minutes=10),
    last_event_at: datetime | None = None,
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
            "w": tenant[2] if origin == "runtime" else None,
            "trace": uuid7().hex,
            "origin": origin,
            "status": status,
            "started": started_at,
            "last": created_at if last_event_at is None else last_event_at,
            "at": created_at,
        },
    )
    await admin.commit()
    return execution_id


async def _rows(admin: AsyncConnection) -> dict[UUID, Any]:
    result = await admin.execute(
        text(
            "SELECT id, status, error_type, started_at, ended_at, duration_ms, last_event_at"
            " FROM executions"
        )
    )
    await admin.rollback()
    return {row.id: row for row in result}


async def test_resends_lost_pending_runs_at_most_every_five_minutes(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    lost = await _execution(admin, tenant, status="PENDING")
    fresh = await _execution(admin, tenant, status="PENDING", created_at=NOW - timedelta(minutes=4))
    recently_sent = await _execution(
        admin, tenant, status="PENDING", last_event_at=NOW - timedelta(minutes=1)
    )
    with capture_logs() as logs:
        assert await reaper.reap_runtime(database, NOW, fake) == (1, 0)
    assert fake.sent == [(RUN_WORKFLOW, [str(tenant[0]), str(lost)], DEADLINE_S + 30)]
    assert logs == [
        {
            "event": "runtime_executions_resent",
            "log_level": "info",
            "tenant_id": str(tenant[0]),
            "count": 1,
        }
    ]
    rows = await _rows(admin)
    assert rows[lost].last_event_at == NOW
    assert rows[lost].status == "PENDING"
    assert rows[fresh].last_event_at == NOW - timedelta(minutes=4)
    assert rows[recently_sent].last_event_at == NOW - timedelta(minutes=1)

    # A row is sent again only once its last send is more than five minutes old.
    fake.sent.clear()
    assert await reaper.reap_runtime(database, NOW + timedelta(minutes=1), fake) == (0, 0)
    assert await reaper.reap_runtime(database, NOW + timedelta(minutes=5), fake) == (2, 0)
    assert {args[1] for _, args, _ in fake.sent} == {str(fresh), str(recently_sent)}
    fake.sent.clear()
    later = NOW + timedelta(minutes=5, seconds=1)
    assert await reaper.reap_runtime(database, later, fake) == (1, 0)
    assert [args[1] for _, args, _ in fake.sent] == [str(lost)]


async def test_broker_outage_stamps_rows_without_flooding(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    for _ in range(3):
        await _execution(admin, tenant, status="PENDING")
    fake.fail = ConnectionError("broker down")
    calls: list[list[str]] = []

    async def count(args: list[str]) -> None:
        calls.append(args)

    fake.on_send = count
    with capture_logs() as logs:
        assert await reaper.reap_runtime(database, NOW, fake) == (0, 0)
    assert len(calls) == 1
    assert logs == [
        {
            "event": "reaper_tenant_failed",
            "log_level": "warning",
            "tenant_id": str(tenant[0]),
            "error": "ConnectionError",
        }
    ]
    assert {row.last_event_at for row in (await _rows(admin)).values()} == {NOW}
    assert await reaper.reap_runtime(database, NOW + timedelta(minutes=1), fake) == (0, 0)
    assert len(calls) == 1


async def test_resends_stop_when_workers_stay_down(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    stuck = await _execution(admin, tenant, status="PENDING", created_at=NOW)
    for beat in range(1, 25):
        await reaper.reap_runtime(database, NOW + beat * timedelta(minutes=5, seconds=1), fake)
    # One send per five minutes until the row is failed: bounded however long workers are down.
    assert len(fake.sent) <= reaper.PENDING_MAX_AGE / reaper.PENDING_AFTER
    row = (await _rows(admin))[stuck]
    assert (row.status, row.error_type, row.started_at) == ("FAILED", "not_started", None)
    assert row.ended_at is not None


async def test_row_past_max_age_is_failed_not_sent(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    # Due for a resend and also just past the age where it must fail instead.
    expired = await _execution(
        admin,
        tenant,
        status="PENDING",
        created_at=NOW - reaper.PENDING_MAX_AGE - timedelta(seconds=1),
        last_event_at=NOW - reaper.PENDING_AFTER - timedelta(seconds=1),
    )
    assert await reaper.reap_runtime(database, NOW, fake) == (0, 1)
    assert fake.sent == []
    row = (await _rows(admin))[expired]
    assert (row.status, row.error_type) == ("FAILED", "not_started")


async def test_fails_runs_past_deadline_and_grace(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    limit = timedelta(seconds=DEADLINE_S + reaper.DEADLINE_GRACE_S)
    overdue = await _execution(
        admin, tenant, status="RUNNING", started_at=NOW - limit - timedelta(seconds=1)
    )
    on_time = await _execution(admin, tenant, status="RUNNING", started_at=NOW - limit)
    with capture_logs() as logs:
        assert await reaper.reap_runtime(database, NOW, fake) == (0, 1)
    assert [entry["event"] for entry in logs] == ["runtime_deadlines_exceeded"]
    rows = await _rows(admin)
    row = rows[overdue]
    assert (row.status, row.error_type, row.ended_at) == ("FAILED", "deadline_exceeded", NOW)
    assert row.duration_ms == (limit + timedelta(seconds=1)).total_seconds() * 1000
    assert rows[on_time].status == "RUNNING"
    assert fake.sent == []


async def test_sdk_rows_untouched_and_runtime_rows_left_by_sdk_reaper(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    old = NOW - timedelta(days=1)
    sdk_pending = await _execution(admin, tenant, status="PENDING", origin="sdk")
    sdk_running = await _execution(
        admin, tenant, status="RUNNING", origin="sdk", started_at=old, last_event_at=old
    )
    demo = await _execution(
        admin, tenant, status="RUNNING", origin="demo", started_at=old, last_event_at=old
    )
    runtime_running = await _execution(
        admin, tenant, status="RUNNING", started_at=NOW - timedelta(seconds=10), last_event_at=old
    )
    before = await _rows(admin)
    assert await reaper.reap_runtime(database, NOW, fake) == (0, 0)
    assert fake.sent == []
    # The sdk reaper fails stale sdk rows only, never a runtime one.
    assert await sdk_reaper.reap_abandoned(database, NOW, 30) == 1
    after = await _rows(admin)
    assert after[sdk_running].status == "FAILED"
    for untouched in (sdk_pending, demo, runtime_running):
        assert after[untouched] == before[untouched]


async def test_terminal_and_cancelled_rows_untouched(
    admin: AsyncConnection, database: Database, fake: FakeProducer
) -> None:
    tenant = await _tenant(admin)
    old = NOW - timedelta(days=1)
    for status in ("COMPLETED", "FAILED", "CANCELLED"):
        await _execution(admin, tenant, status=status, started_at=old)
    before = await _rows(admin)
    assert await reaper.reap_runtime(database, NOW, fake) == (0, 0)
    assert await _rows(admin) == before


async def test_tenant_isolation(
    admin: AsyncConnection,
    database: Database,
    fake: FakeProducer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken, healthy, deleted = (
        await _tenant(admin),
        await _tenant(admin),
        await _tenant(admin, deleted=True),
    )
    for tenant in (broken, healthy, deleted):
        await _execution(admin, tenant, status="PENDING")
        await _execution(admin, tenant, status="RUNNING", started_at=NOW - timedelta(hours=1))
    real = reaper._fail_batch

    async def fail_one(db: Database, tenant_id: UUID, now: datetime) -> int:
        if tenant_id == broken[0]:
            raise RuntimeError(f"boom {tenant_id}")
        return await real(db, tenant_id, now)

    monkeypatch.setattr(reaper, "_fail_batch", fail_one)
    with capture_logs() as logs:
        assert await reaper.reap_runtime(database, NOW, fake) == (2, 1)
    failures = [entry for entry in logs if entry["event"] == "reaper_tenant_failed"]
    assert failures == [
        {
            "event": "reaper_tenant_failed",
            "log_level": "warning",
            "tenant_id": str(broken[0]),
            "error": "RuntimeError",
        }
    ]
    sent_tenants = {args[0] for _, args, _ in fake.sent}
    assert sent_tenants == {str(broken[0]), str(healthy[0])}
    statuses = await admin.execute(
        text("SELECT tenant_id, status FROM executions WHERE started_at IS NOT NULL")
    )
    await admin.rollback()
    by_tenant = {row.tenant_id: row.status for row in statuses}
    assert by_tenant == {broken[0]: "RUNNING", healthy[0]: "FAILED", deleted[0]: "RUNNING"}


async def test_batches_and_round_cap(
    admin: AsyncConnection,
    database: Database,
    fake: FakeProducer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reaper, "BATCH", 2)
    monkeypatch.setattr(reaper, "MAX_ROUNDS", 2)
    tenant = await _tenant(admin)
    for _ in range(5):
        await _execution(admin, tenant, status="RUNNING", started_at=NOW - timedelta(hours=1))
    with capture_logs() as logs:
        assert await reaper.reap_runtime(database, NOW, fake) == (0, 4)
    assert "reaper_round_cap_hit" in [entry["event"] for entry in logs]
    assert await reaper.reap_runtime(database, NOW, fake) == (0, 1)
