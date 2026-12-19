"""Fails sdk executions that stopped sending events (state machine: RUNNING to abandoned).

A system action over possibly many rows, so it writes one log line per tenant, no audit.
"""

from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

import structlog
from sqlalchemy import ColumnElement, Uuid, and_, any_, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY

from agentops_server.db.database import Database
from agentops_server.db.tables import executions, tenants
from agentops_server.modules.executions.service import (
    bound_lock_waits,
    duration_ms,
    retry_deadlocks,
)

BATCH: Final = 500
MAX_ROUNDS: Final = 20

logger = structlog.get_logger(__name__)


async def live_tenants(db: Database) -> list[UUID]:
    async with db.auth_session() as session:
        query = select(tenants.c.id).where(tenants.c.deleted_at.is_(None)).order_by(tenants.c.id)
        return list((await session.scalars(query)).all())


def _stale(tenant_id: UUID, cutoff: datetime) -> ColumnElement[bool]:
    return and_(
        executions.c.tenant_id == tenant_id,
        executions.c.origin == "sdk",
        executions.c.status == "RUNNING",
        executions.c.last_event_at < cutoff,
    )


async def _reap_batch(db: Database, tenant_id: UUID, cutoff: datetime) -> int:
    async with db.tenant_session(tenant_id) as session:
        await bound_lock_waits(session)
        ids = list(
            (
                await session.scalars(
                    select(executions.c.id)
                    .where(_stale(tenant_id, cutoff))
                    .order_by(executions.c.last_event_at)
                    .limit(BATCH)
                    # A row held by ingestion or a completion is left for the next run.
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        if not ids:
            return 0
        # The predicates stay as a guard; the selected rows are locked, so they still hold.
        reaped = (
            await session.scalars(
                update(executions)
                .where(executions.c.id == any_(literal(ids, ARRAY(Uuid))))
                .where(_stale(tenant_id, cutoff))
                .values(
                    status="FAILED",
                    error_type="abandoned",
                    ended_at=executions.c.last_event_at,
                    duration_ms=duration_ms(executions.c.started_at, executions.c.last_event_at),
                )
                .returning(executions.c.id)
            )
        ).all()
        await session.commit()
    return len(reaped)


async def _reap_tenant(db: Database, tenant_id: UUID, cutoff: datetime) -> int:
    total = 0
    try:
        for _ in range(MAX_ROUNDS):
            count = await retry_deadlocks(lambda: _reap_batch(db, tenant_id, cutoff))
            total += count
            if count < BATCH:
                break
        else:
            logger.warning("reaper_round_cap_hit", tenant_id=str(tenant_id), rounds=MAX_ROUNDS)
    except Exception as exc:
        # One tenant's failure must not stop the others; the class only, never payloads.
        logger.warning("reaper_tenant_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
    # Earlier rounds committed, so they are counted even when a later one failed.
    if total:
        logger.info("executions_abandoned", tenant_id=str(tenant_id), count=total)
    return total


async def reap_abandoned(db: Database, now: datetime, timeout_min: int) -> int:
    """Total count of executions failed as abandoned, over every live tenant."""
    cutoff = now - timedelta(minutes=timeout_min)
    return sum([await _reap_tenant(db, tenant_id, cutoff) for tenant_id in await live_tenants(db)])
