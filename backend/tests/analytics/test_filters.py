"""The common filters, the origin default, range validation and timeseries buckets."""

from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from tests.analytics.conftest import ROUTES, Seed, call, data, iso
from tests.conftest import FakeClock
from tests.tenants.conftest import Member


async def _count(client: AsyncClient, owner: Member, **params: Any) -> int:
    count: int = (await data(client, owner, "overview", **params))["executions"]
    return count


async def test_execution_level_filters(client: AsyncClient, owner: Member, seed: Seed) -> None:
    hour = timedelta(hours=1)
    cases: list[tuple[dict[str, Any], int]] = [
        ({}, 7),
        ({"agent_id": seed.agents["alpha"]}, 3),
        ({"agent_id": str(uuid7())}, 0),
        ({"provider": "openai"}, 3),
        ({"provider": " OpenAI "}, 3),
        ({"model": "claude-x"}, 2),
        ({"provider": "openai", "model": "claude-x"}, 0),
        ({"status": "FAILED"}, 3),
        ({"origin": "demo"}, 1),
        ({"origin": "runtime"}, 1),
        ({"origin": "sdk"}, 6),
        ({"from": iso(seed.day + 3 * hour), "to": iso(seed.day + 4 * hour)}, 2),
    ]
    for params, expected in cases:
        assert await _count(client, owner, **(seed.window | params)) == expected, params


async def test_default_window(
    client: AsyncClient, owner: Member, seed: Seed, clock: FakeClock
) -> None:
    hour = timedelta(hours=1)
    # The execution ten days back stays out of the default seven days.
    assert await _count(client, owner) == 7
    assert await _count(client, owner, to=iso(seed.day + 2 * hour)) == 2
    assert await _count(client, owner, **{"from": iso(seed.day + 4 * hour)}) == 3
    future = iso(clock.now + hour)
    response = await call(client, owner, "overview", **{"from": future})
    assert response.status_code == 422, response.text


async def test_span_level_filters(client: AsyncClient, owner: Member, seed: Seed) -> None:
    async def models(**params: Any) -> list[tuple[str, int]]:
        rows = await data(client, owner, "llm", **(seed.window | params))
        return [(row["model"], row["calls"]) for row in rows]

    assert await models(provider="openai") == [("gpt-4o", 3)]
    assert await models(model="m1") == [("m1", 1)]
    assert await models(agent_id=seed.agents["beta"]) == [("claude-x", 1), ("gpt-4o", 1)]
    assert await models(status="COMPLETED") == [("gpt-4o", 2)]
    assert await models(origin="demo") == [("mock-small", 1)]
    assert await models(agent_id=str(uuid7())) == []
    latency = await data(client, owner, "latency", **(seed.window | {"provider": "openai"}))
    assert [(row["kind"], row["count"]) for row in latency["by_span_kind"]] == [("llm_call", 3)]
    costs = await data(client, owner, "costs", **(seed.window | {"provider": "openai"}))
    assert (costs["cost_usd"], costs["unknown_cost_executions"]) == ("0.031000", 0)
    assert [row["provider"] for row in costs["by_provider"]] == ["openai"]


async def test_cost_totals_keep_to_the_filtered_provider(
    client: AsyncClient, owner: Member, seed: Seed
) -> None:
    costs = await data(client, owner, "costs", **(seed.window | {"provider": "anthropic"}))
    assert (costs["cost_usd"], costs["unknown_cost_executions"]) == ("0.000000", 2)
    assert costs["by_provider"] == [{"provider": "anthropic", "cost_usd": "0.000000", "calls": 2}]
    by_agent = costs["by_agent"]
    assert sorted((row["name"], row["cost_usd"], row["executions"]) for row in by_agent) == [
        ("alpha", "0.000000", 1),
        ("beta", "0.000000", 1),
    ]


@pytest.mark.parametrize(
    "params",
    [
        {"to": "0001-01-02T00:00:00Z"},
        {"to": "0001-01-05T00:00:00Z"},
        {"from": "0001-01-01T00:30:00Z", "to": "0001-01-01T03:00:00Z"},
        {"from": "0001-01-02T00:00:00Z", "to": "0001-01-09T00:00:00Z", "bucket": "week"},
    ],
)
async def test_far_past_windows_are_refused(
    client: AsyncClient, owner: Member, params: dict[str, str]
) -> None:
    for route in ROUTES:
        if "bucket" in params and route != "timeseries":
            continue
        response = await call(client, owner, route, **params)
        assert response.status_code == 422, (route, response.text)


async def test_demo_tenant_defaults_to_demo(
    client: AsyncClient, owner: Member, seed: Seed, admin: AsyncConnection
) -> None:
    await admin.execute(
        text("UPDATE tenants SET is_demo = true WHERE id = :t"), {"t": owner.tenant_id}
    )
    await admin.commit()
    assert await _count(client, owner, **seed.window) == 1
    assert await _count(client, owner, origin="sdk", **seed.window) == 6
    rows = await data(client, owner, "llm", **seed.window)
    assert [row["provider"] for row in rows] == ["mock"]


@pytest.mark.parametrize(
    "params",
    [
        {"bucket": "day"},
        {"limit": "5"},
        {"from_": "2026-12-01T00:00:00Z", "unknown": "1"},
        {"status": "DONE"},
        {"origin": "import"},
        {"agent_id": "not-a-uuid"},
        {"provider": "Not valid!"},
        {"from": "2026-12-01T00:00:00"},
        {"from": "2026-12-02T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
    ],
)
async def test_invalid_parameters(client: AsyncClient, owner: Member, params: Any) -> None:
    response = await call(client, owner, "overview", **params)
    assert response.status_code == 422, response.text
    assert all(set(error) == {"loc", "msg"} for error in response.json().get("errors", []))


async def test_range_limits(client: AsyncClient, owner: Member, clock: FakeClock) -> None:
    def window(days: int) -> dict[str, str]:
        return {"from": iso(clock.now - timedelta(days=days)), "to": iso(clock.now)}

    for route in ("overview", "timeseries"):
        assert (await call(client, owner, route, **window(366))).status_code == 200
        assert (await call(client, owner, route, **window(367))).status_code == 422
    for route in ("costs", "latency", "llm"):
        assert (await call(client, owner, route, **window(90))).status_code == 200
        response = await call(client, owner, route, **window(91))
        assert response.status_code == 422, route
        assert response.json()["detail"] == "from and to must be at most 90 days apart"
    for route in ROUTES:
        assert (
            await call(client, owner, route, to=iso(clock.now - timedelta(days=400)))
        ).status_code == 200


async def _buckets(
    client: AsyncClient, owner: Member, start: datetime, days: float, **params: Any
) -> list[str]:
    end = start + timedelta(days=days)
    rows = await data(client, owner, "timeseries", **{"from": iso(start), "to": iso(end)}, **params)
    return [row["bucket_start"] for row in rows]


async def test_bucket_choice(client: AsyncClient, owner: Member, clock: FakeClock) -> None:
    midnight = clock.now.replace(hour=0, minute=0, second=0) - timedelta(days=200)
    assert len(await _buckets(client, owner, midnight, 2)) == 48
    assert len(await _buckets(client, owner, midnight, 2 + 1 / 24)) == 3
    assert len(await _buckets(client, owner, midnight, 90)) == 90
    weeks = await _buckets(client, owner, midnight, 91)
    assert all(datetime.fromisoformat(start).weekday() == 0 for start in weeks)
    assert datetime.fromisoformat(weeks[0]) <= midnight < datetime.fromisoformat(weeks[1])
    assert len(await _buckets(client, owner, midnight, 2, bucket="day")) == 2
    assert len(await _buckets(client, owner, midnight, 83, bucket="hour")) == 1992
    hourly = {"from": iso(midnight), "to": iso(midnight + timedelta(days=84)), "bucket": "hour"}
    response = await call(client, owner, "timeseries", **hourly)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "the range holds more than 2000 hour buckets"
    # An unaligned range keeps the partial buckets at both ends.
    assert len(await _buckets(client, owner, midnight + timedelta(minutes=30), 1)) == 25
