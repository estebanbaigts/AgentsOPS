"""The two runtime reapers: lost enqueues are sent again, runs past their deadline fail.

PENDING runs no worker picked up within PENDING_MAX_AGE fail as not_started.

Same shape as the sdk reaper: live tenants through the auth role, then batches of at most
500 rows per tenant session with FOR UPDATE SKIP LOCKED, one tenant's failure isolated.
"""

from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import (
    ColumnElement,
    DateTime,
    Uuid,
    and_,
    any_,
    case,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY

from agentops_server.db.database import Database
from agentops_server.db.tables import executions, workflows
from agentops_server.modules.executions.reaper import BATCH, MAX_ROUNDS, live_tenants
from agentops_server.modules.executions.service import (
    bound_lock_waits,
    duration_ms,
    retry_deadlocks,
)
from agentops_server.modules.runtime.queue import enqueue

PENDING_AFTER: Final = timedelta(minutes=5)
# Past this a PENDING run is failed, so resends stay bounded and its concurrency slot frees.
PENDING_MAX_AGE: Final = timedelta(hours=1)
DEADLINE_GRACE_S: Final = 60

logger = structlog.get_logger(__name__)


def _ids(ids: list[UUID]) -> ColumnElement[bool]:
    return executions.c.id == any_(literal(ids, ARRAY(Uuid)))


def _workflow_join() -> ColumnElement[bool]:
    return and_(
        workflows.c.tenant_id == executions.c.tenant_id, workflows.c.id == executions.c.workflow_id
    )


def _pending(tenant_id: UUID, cutoff: datetime) -> ColumnElement[bool]:
    # last_event_at holds the last enqueue, so a row is sent at most once per 5 minutes.
    return and_(
        executions.c.tenant_id == tenant_id,
        executions.c.origin == "runtime",
        executions.c.status == "PENDING",
        executions.c.created_at < cutoff,
        executions.c.last_event_at < cutoff,
    )


def _overdue(tenant_id: UUID, now: datetime) -> ColumnElement[bool]:
    """RUNNING past its deadline and grace, or PENDING with no worker for PENDING_MAX_AGE."""
    deadline = workflows.c.definition["deadline_s"].as_integer() + DEADLINE_GRACE_S
    return and_(
        executions.c.tenant_id == tenant_id,
        executions.c.origin == "runtime",
        _workflow_join(),
        or_(
            and_(
                executions.c.status == "RUNNING",
                executions.c.started_at + func.make_interval(0, 0, 0, 0, 0, 0, deadline) < now,
            ),
            and_(
                executions.c.status == "PENDING",
                executions.c.created_at < now - PENDING_MAX_AGE,
            ),
        ),
    )


async def _resend_batch(db: Database, tenant_id: UUID, now: datetime, producer: Any) -> int:
    cutoff = now - PENDING_AFTER
    async with db.tenant_session(tenant_id) as session:
        await bound_lock_waits(session)
        rows = (
            await session.execute(
                select(executions.c.id, workflows.c.definition["deadline_s"].as_integer())
                .join(workflows, _workflow_join())
                .where(_pending(tenant_id, cutoff))
                .order_by(executions.c.last_event_at)
                .limit(BATCH)
                .with_for_update(of=executions, skip_locked=True)
            )
        ).all()
        if not rows:
            return 0
        deadlines = {row[0]: row[1] for row in rows}
        # Stamped before the send, so a broker outage never turns into a message flood.
        sent = (
            await session.scalars(
                update(executions)
                .where(_ids(list(deadlines)), _pending(tenant_id, cutoff))
                .values(last_event_at=now)
                .returning(executions.c.id)
            )
        ).all()
        await session.commit()
    for execution_id in sent:
        await enqueue(producer, tenant_id, execution_id, deadlines[execution_id])
    return len(sent)


async def _fail_batch(db: Database, tenant_id: UUID, now: datetime) -> int:
    async with db.tenant_session(tenant_id) as session:
        await bound_lock_waits(session)
        ids = list(
            (
                await session.scalars(
                    select(executions.c.id)
                    .join(workflows, _workflow_join())
                    .where(_overdue(tenant_id, now))
                    .order_by(executions.c.started_at)
                    .limit(BATCH)
                    # A row the runner is writing is left for the next run.
                    .with_for_update(of=executions, skip_locked=True)
                )
            ).all()
        )
        if not ids:
            return 0
        failed = (
            await session.scalars(
                update(executions)
                .where(_ids(ids), _overdue(tenant_id, now))
                .values(
                    status="FAILED",
                    error_type=case(
                        (executions.c.status == "PENDING", "not_started"),
                        else_="deadline_exceeded",
                    ),
                    ended_at=now,
                    duration_ms=duration_ms(executions.c.started_at, literal(now, DateTime(True))),
                )
                .returning(executions.c.id)
            )
        ).all()
        await session.commit()
    return len(failed)


async def _rounds(tenant_id: UUID, event: str, batch: Any) -> int:
    total = 0
    try:
        for _ in range(MAX_ROUNDS):
            count = await retry_deadlocks(batch)
            total += count
            if count < BATCH:
                break
        else:
            logger.warning("reaper_round_cap_hit", tenant_id=str(tenant_id), rounds=MAX_ROUNDS)
    except Exception as exc:
        # The class only: an error from the broker or the database may quote its input.
        logger.warning("reaper_tenant_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
    if total:
        logger.info(event, tenant_id=str(tenant_id), count=total)
    return total


async def reap_runtime(db: Database, now: datetime, producer: Any) -> tuple[int, int]:
    """(executions sent again, executions failed past their deadline) over every live tenant."""
    resent = failed = 0
    for tenant_id in await live_tenants(db):
        # Failing first, so a row past PENDING_MAX_AGE is not sent one last time.
        failed += await _rounds(
            tenant_id, "runtime_deadlines_exceeded", lambda t=tenant_id: _fail_batch(db, t, now)
        )
        resent += await _rounds(
            tenant_id,
            "runtime_executions_resent",
            lambda t=tenant_id: _resend_batch(db, t, now, producer),
        )
    return resent, failed
