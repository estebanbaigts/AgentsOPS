"""A seeded tenant for /analytics: three agents, every status, and llm spans of each cost source.

Rows are written with the migrator role, so the tests fix every duration, cost and date.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from tests.conftest import FakeClock, insert_workflow
from tests.executions.conftest import ingest_key, read_key  # noqa: F401
from tests.tenants.conftest import Member, add_member, owner  # noqa: F401

ANALYTICS = "/api/v1/analytics"
ROUTES = ("overview", "timeseries", "costs", "latency", "llm")


@dataclass(frozen=True)
class Seed:
    day: datetime
    agents: dict[str, str]
    window: dict[str, str]


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


async def call(
    client: AsyncClient, caller: Member | dict[str, str], route: str, **params: Any
) -> Response:
    headers = caller if isinstance(caller, dict) else caller.headers
    return await client.get(f"{ANALYTICS}/{route}", headers=headers, params=params)


async def data(
    client: AsyncClient, caller: Member | dict[str, str], route: str, **params: Any
) -> Any:
    response = await call(client, caller, route, **params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def insert_agent(admin: AsyncConnection, tenant_id: str, name: str, at: datetime) -> str:
    agent_id = uuid7()
    await admin.execute(
        text(
            "INSERT INTO agents (id, tenant_id, name, source, status, created_at, updated_at)"
            " VALUES (:id, :t, :name, 'ui', 'active', :at, :at)"
        ),
        {"id": agent_id, "t": tenant_id, "name": name, "at": at},
    )
    return str(agent_id)


async def insert_execution(
    admin: AsyncConnection, tenant_id: str, agent_id: str, created_at: datetime, **fields: Any
) -> str:
    execution_id = uuid7()
    values: dict[str, Any] = {
        "origin": "sdk",
        "status": "COMPLETED",
        "duration_ms": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": Decimal(0),
        "cost_complete": True,
        "error_type": None,
        **fields,
    }
    values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
    values["workflow_id"] = (
        await insert_workflow(admin, tenant_id, agent_id) if values["origin"] == "runtime" else None
    )
    await admin.execute(
        text(
            "INSERT INTO executions (id, tenant_id, agent_id, workflow_id, trace_id, origin,"
            " status, duration_ms, input_tokens, output_tokens, total_tokens, cost_usd,"
            " cost_complete, error_type, created_at) VALUES (:id, :t, :a, :workflow_id, :trace,"
            " :origin, :status, :duration_ms, :input_tokens, :output_tokens, :total_tokens,"
            " :cost_usd, :cost_complete, :error_type, :at)"
        ),
        {
            "id": execution_id,
            "t": tenant_id,
            "a": agent_id,
            "trace": os.urandom(16).hex(),
            "at": created_at,
            **values,
        },
    )
    return str(execution_id)


async def insert_span(
    admin: AsyncConnection, tenant_id: str, execution_id: str, started_at: datetime, **fields: Any
) -> None:
    values: dict[str, Any] = {
        "kind": "llm_call",
        "status": "ok",
        "duration_ms": None,
        "provider": None,
        "model": None,
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "cost_source": None,
        **fields,
    }
    await admin.execute(
        text(
            "INSERT INTO spans (id, tenant_id, execution_id, span_id, kind, name, status,"
            " started_at, duration_ms, provider, model, input_tokens, output_tokens, cost_usd,"
            " cost_source) VALUES (:id, :t, :e, :sid, :kind, 'step', :status, :at, :duration_ms,"
            " :provider, :model, :input_tokens, :output_tokens, :cost_usd, :cost_source)"
        ),
        {
            "id": uuid7(),
            "t": tenant_id,
            "e": execution_id,
            "sid": os.urandom(8).hex(),
            "at": started_at,
            **values,
        },
    )


def _llm(provider: str, model: str, **fields: Any) -> dict[str, Any]:
    return {"provider": provider, "model": model, **fields}


async def seed_tenant(admin: AsyncConnection, tenant_id: str, day: datetime) -> dict[str, str]:
    """Seven sdk and runtime executions on day, one demo, one ten days earlier."""
    agents = {name: await insert_agent(admin, tenant_id, name, day) for name in ("alpha", "beta")}
    agents["gamma"] = await insert_agent(admin, tenant_id, "gamma", day)
    hour = timedelta(hours=1)
    alpha, beta, gamma = agents["alpha"], agents["beta"], agents["gamma"]
    cents = Decimal("0.01")

    async def execution(agent: str, at: datetime, **fields: Any) -> str:
        return await insert_execution(admin, tenant_id, agent, at, **fields)

    async def add(execution_id: str, **fields: Any) -> None:
        await insert_span(admin, tenant_id, execution_id, day, **fields)

    e1 = await execution(
        alpha, day + hour, duration_ms=80, input_tokens=100, output_tokens=50, cost_usd=cents
    )
    await add(
        e1,
        duration_ms=60,
        input_tokens=100,
        output_tokens=50,
        cost_usd=cents,
        cost_source="computed",
        **_llm("openai", "gpt-4o"),
    )
    e2 = await execution(
        alpha,
        day + 1.5 * hour,
        duration_ms=400,
        input_tokens=200,
        output_tokens=100,
        cost_usd=2 * cents,
    )
    await add(
        e2,
        duration_ms=300,
        input_tokens=200,
        output_tokens=100,
        cost_usd=2 * cents,
        cost_source="computed",
        **_llm("openai", "gpt-4o"),
    )
    await add(e2, kind="tool_call", duration_ms=50, cost_usd=Decimal(7))
    e3 = await execution(
        alpha,
        day + 3 * hour,
        status="FAILED",
        duration_ms=1200,
        error_type="Timeout",
        input_tokens=10,
        cost_usd=Decimal("0.005"),
        cost_complete=False,
    )
    await add(
        e3,
        status="error",
        duration_ms=900,
        input_tokens=10,
        output_tokens=0,
        cost_source="unknown_model",
        **_llm("anthropic", "claude-x"),
    )
    await add(
        e3,
        duration_ms=100,
        cost_usd=Decimal("0.005"),
        cost_source="client_reported",
        **_llm("custom", "m1"),
    )
    e4 = await execution(
        beta,
        day + 3 * hour,
        status="FAILED",
        duration_ms=400000,
        cost_usd=None,
        cost_complete=False,
    )
    await add(e4, status="unset", **_llm("anthropic", "claude-x"))
    await execution(beta, day + 5 * hour, origin="runtime", status="CANCELLED", duration_ms=50)
    await execution(beta, day + 5 * hour, status="RUNNING")
    e9 = await execution(
        beta,
        day + 6 * hour,
        status="FAILED",
        duration_ms=2000,
        error_type="Timeout",
        input_tokens=5,
        output_tokens=5,
        cost_usd=Decimal("0.001"),
    )
    await add(
        e9,
        duration_ms=1000,
        input_tokens=5,
        output_tokens=5,
        cost_usd=Decimal("0.001"),
        cost_source="computed",
        **_llm("openai", "gpt-4o"),
    )
    demo = await execution(
        gamma, day + 2 * hour, origin="demo", duration_ms=300, cost_usd=Decimal(1)
    )
    await add(
        demo,
        duration_ms=10,
        cost_usd=Decimal(1),
        cost_source="computed",
        **_llm("mock", "mock-small"),
    )
    old = await execution(alpha, day - timedelta(days=10), duration_ms=10, cost_usd=Decimal(5))
    await add(
        old, duration_ms=10, cost_usd=Decimal(5), cost_source="computed", **_llm("openai", "gpt-4o")
    )
    await admin.commit()
    return agents


@pytest.fixture
async def seed(
    owner: Member,  # noqa: F811
    admin: AsyncConnection,
    clock: FakeClock,
) -> Seed:
    day = clock.now.replace(hour=0, minute=0, second=0) - timedelta(days=2)
    agents = await seed_tenant(admin, owner.tenant_id, day)
    return Seed(day, agents, {"from": iso(day), "to": iso(day + timedelta(days=1))})
