"""Reuses the owner and member fixtures of tests/tenants; agents are created through the API."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import bearer
from tests.tenants.conftest import Member, add_member, owner  # noqa: F401

AGENTS = "/api/v1/agents"
NO_STATS = {
    "executions": 0,
    "success_rate": None,
    "last_execution_at": None,
    "p50_duration_ms": None,
    "total_cost_usd": "0",
}


def with_stats(agent: dict[str, Any], stats: dict[str, Any] = NO_STATS) -> dict[str, Any]:
    """GET /agents/{id} returns the item plus its computed statistics."""
    return {**agent, "stats": stats}


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


async def create_agent(client: AsyncClient, caller: Member, **fields: Any) -> dict[str, Any]:
    response = await client.post(AGENTS, headers=caller.headers, json={"name": "agent", **fields})
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def api_key(client: AsyncClient, creator: Member, scopes: list[str]) -> dict[str, str]:
    response = await client.post(
        "/api/v1/api-keys", headers=creator.headers, json={"name": "k", "scopes": scopes}
    )
    assert response.status_code == 201, response.text
    return bearer(response.json()["data"]["key"])


async def agent_audit(admin: AsyncConnection) -> list[tuple[str, str, dict[str, Any]]]:
    """(action, target_id, details) of every agent audit row, oldest first."""
    rows = (
        await admin.execute(
            text(
                "SELECT action, target_id, details FROM audit_logs "
                "WHERE action LIKE 'agent.%' ORDER BY created_at, id"
            )
        )
    ).all()
    await admin.rollback()
    return [(row.action, row.target_id, row.details) for row in rows]
