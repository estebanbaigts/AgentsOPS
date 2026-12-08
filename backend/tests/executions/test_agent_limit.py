"""A tenant holds at most MAX_AGENTS_PER_TENANT agents, however they are created."""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from agentops_server.modules.agents.service import MAX_AGENTS_PER_TENANT, lock_agent_creation
from tests.agents.conftest import AGENTS
from tests.conftest import new_client, wait_for_lock_waiter
from tests.executions.conftest import EXECUTIONS, ingest, trace_id
from tests.tenants.conftest import Member


async def _fill(admin: AsyncConnection, tenant_id: str, count: int) -> None:
    await admin.execute(
        text(
            "INSERT INTO agents (id, tenant_id, name, source, status, config, created_at,"
            " updated_at) SELECT gen_random_uuid(), :t, 'seed-' || n, 'ui', 'active', '{}',"
            " now(), now() FROM generate_series(1, :n) AS n"
        ),
        {"t": tenant_id, "n": count},
    )
    await admin.commit()


async def _count(admin: AsyncConnection) -> int:
    count = await admin.scalar(text("SELECT count(*) FROM agents"))
    await admin.rollback()
    return int(count)


def _limited(response: Response) -> bool:
    return response.status_code == 409 and response.json()["type"].endswith("/agent_limit")


async def test_cap_on_every_create_route(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    await _fill(admin, owner.tenant_id, MAX_AGENTS_PER_TENANT)
    assert _limited(await client.post(AGENTS, headers=owner.headers, json={"name": "new"}))
    response = await client.post(
        EXECUTIONS, headers=ingest_key, json={"trace_id": trace_id(), "agent_name": "new"}
    )
    assert _limited(response)
    items = [
        {"type": "execution", "trace_id": trace_id(), "agent_name": "new"},
        {"type": "execution", "trace_id": trace_id(), "agent_name": "seed-7"},
    ]
    result = await ingest(client, ingest_key, items)
    assert result["accepted"] == 1
    assert [(r["index"], r["code"]) for r in result["rejected"]] == [(0, "agent_limit")]
    assert await _count(admin) == MAX_AGENTS_PER_TENANT


async def test_existing_name_at_cap(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    await _fill(admin, owner.tenant_id, MAX_AGENTS_PER_TENANT)
    response = await client.post(
        EXECUTIONS, headers=ingest_key, json={"trace_id": trace_id(), "agent_name": "seed-1"}
    )
    assert response.status_code == 201, response.text
    taken = await client.post(AGENTS, headers=owner.headers, json={"name": "seed-2"})
    assert taken.json()["type"].endswith("/agent_name_taken")
    assert await _count(admin) == MAX_AGENTS_PER_TENANT


async def test_concurrent_creates_stop_at_cap(
    app: Any, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    await _fill(admin, owner.tenant_id, MAX_AGENTS_PER_TENANT - 1)
    clients = [new_client(app) for _ in range(5)]
    try:
        responses = await asyncio.gather(
            *(
                c.post(AGENTS, headers=owner.headers, json={"name": f"ui-{i}"})
                for i, c in enumerate(clients)
            ),
            *(
                c.post(
                    EXECUTIONS,
                    headers=ingest_key,
                    json={"trace_id": trace_id(), "agent_name": f"sdk-{i}"},
                )
                for i, c in enumerate(clients)
            ),
        )
    finally:
        for c in clients:
            await c.aclose()
    assert sum(r.status_code == 201 for r in responses) == 1
    assert sum(_limited(r) for r in responses) == len(responses) - 1
    assert await _count(admin) == MAX_AGENTS_PER_TENANT


@pytest.mark.parametrize("route", ["agents", "executions"])
async def test_create_waits_for_a_pending_create(
    *,
    route: str,
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
    migrator_engine: AsyncEngine,
) -> None:
    await _fill(admin, owner.tenant_id, MAX_AGENTS_PER_TENANT - 1)
    if route == "agents":
        post = client.post(AGENTS, headers=owner.headers, json={"name": "late"})
    else:
        body = {"trace_id": trace_id(), "agent_name": "late"}
        post = client.post(EXECUTIONS, headers=ingest_key, json=body)
    async with migrator_engine.connect() as racer, AsyncSession(bind=racer) as session:
        await lock_agent_creation(session, UUID(owner.tenant_id))
        await session.execute(
            text(
                "INSERT INTO agents (id, tenant_id, name, source, status, config, created_at,"
                " updated_at) VALUES (gen_random_uuid(), :t, 'racer', 'ui', 'active', '{}',"
                " now(), now())"
            ),
            {"t": owner.tenant_id},
        )
        request = asyncio.create_task(post)
        await wait_for_lock_waiter(admin)
        await session.commit()
        assert _limited(await request)
    assert await _count(admin) == MAX_AGENTS_PER_TENANT
