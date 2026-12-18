"""Gate 4 for /analytics: tenant B's rows never reach tenant A's aggregates, on any route."""

import re
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tests.conftest import FakeClock
from tests.isolation.conftest import World

ROUTES = ("overview", "timeseries", "costs", "latency", "llm")


async def _llm_span(client: AsyncClient, world: World, provider: str) -> None:
    response = await client.post(
        f"/api/v1/executions/{world.execution_id}/events",
        headers=world.owner.headers,
        json={
            "items": [
                {
                    "span_id": "0f0e0d0c0b0a0908",
                    "kind": "llm_call",
                    "name": "call",
                    "phase": "complete",
                    "start_time": "2026-12-03T10:15:00Z",
                    "end_time": "2026-12-03T10:15:01Z",
                    "attributes": {"gen_ai.system": provider, "gen_ai.request.model": "m"},
                    "usage": {"input_tokens": 7, "cost_usd": 3},
                }
            ]
        },
    )
    assert response.json() == {"accepted": 1, "rejected": []}, response.text


async def _all(client: AsyncClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    results = {}
    for route in ROUTES:
        response = await client.get(f"/api/v1/analytics/{route}", headers=headers, params=params)
        assert response.status_code == 200, (route, response.text)
        results[route] = response.json()["data"]
    return results


async def test_analytics_never_show_another_tenant(
    client: AsyncClient, tenant_a: World, tenant_b: World, clock: FakeClock
) -> None:
    await _llm_span(client, tenant_a, "tenant-a")
    await _llm_span(client, tenant_b, "tenant-b")
    # The default window ends at now, exclusive, and both executions were created at now.
    clock.advance(1)
    for headers in (tenant_a.owner.headers, tenant_a.key_headers):
        results = await _all(client, headers)
        assert tenant_b.agent_id not in str(results)
        assert "tenant-b" not in str(results)
        assert results["overview"]["executions"] == 1
        assert results["overview"]["top_agents"][0]["agent_id"] == tenant_a.agent_id
        assert results["costs"]["cost_usd"] == "3.000000"
        assert [row["provider"] for row in results["llm"]] == ["tenant-a"]
        assert await _all(client, headers, provider="tenant-b") == await _all(
            client, headers, agent_id=tenant_b.agent_id
        )
        foreign = await _all(client, headers, agent_id=tenant_b.agent_id)
        assert foreign["overview"]["executions"] == 0
        assert foreign["overview"]["top_agents"] == []
        assert foreign["costs"]["by_provider"] == []
        assert foreign["latency"]["by_span_kind"] == []
        assert foreign["llm"] == []
        assert {row["executions"] for row in foreign["timeseries"]} == {0}


async def test_queries_name_the_tenant_without_rls(
    *,
    app: FastAPI,
    client: AsyncClient,
    tenant_a: World,
    tenant_b: World,
    clock: FakeClock,
    migrator_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _llm_span(client, tenant_a, "tenant-a")
    await _llm_span(client, tenant_b, "tenant-b")
    clock.advance(1)

    def bypassing(tenant_id: UUID) -> AsyncSession:
        return AsyncSession(migrator_engine, expire_on_commit=False)

    # The migrator role bypasses RLS, so only the explicit tenant_id conditions keep B out.
    monkeypatch.setattr(app.state.db, "tenant_session", bypassing)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        statements.append(statement)

    event.listen(migrator_engine.sync_engine, "before_cursor_execute", record)
    try:
        results = await _all(client, tenant_a.owner.headers)
    finally:
        event.remove(migrator_engine.sync_engine, "before_cursor_execute", record)
    assert tenant_b.agent_id not in str(results)
    assert "tenant-b" not in str(results)
    assert results["overview"]["executions"] == 1
    assert results["costs"]["cost_usd"] == "3.000000"
    assert results["costs"]["by_agent"][0]["executions"] == 1
    assert [row["count"] for row in results["latency"]["by_span_kind"]] == [1, 1]
    assert sum(row["executions"] for row in results["timeseries"]) == 1
    # The spans foreign key carries tenant_id, so no data can tell these apart: read the SQL.
    span_reads = [sql for sql in statements if "FROM spans" in sql]
    assert len(span_reads) == 5
    for sql in span_reads:
        assert re.search(r"\bspans\.tenant_id = \$\d+", sql), sql
        assert "executions.tenant_id = spans.tenant_id" in sql, sql
