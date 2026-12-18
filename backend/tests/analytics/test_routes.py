"""Every /analytics route's shape and numbers on the seeded tenant, and on an empty one."""

from datetime import timedelta

import pytest
from httpx import AsyncClient

from tests.analytics.conftest import ROUTES, Seed, data, iso
from tests.tenants.conftest import Member

HISTOGRAM = [100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000, 300000, None]


async def test_overview(client: AsyncClient, owner: Member, seed: Seed) -> None:
    result = await data(client, owner, "overview", **seed.window)
    assert result == {
        "executions": 7,
        "by_status": {"PENDING": 0, "RUNNING": 1, "COMPLETED": 2, "FAILED": 3, "CANCELLED": 1},
        "success_rate": 0.4,
        "avg_duration_ms": 80736.0,
        "p95_duration_ms": pytest.approx(320400.0),
        "input_tokens": 315,
        "output_tokens": 155,
        "total_tokens": 470,
        "cost_usd": "0.036000",
        "unknown_cost_executions": 2,
        "top_agents": [
            {"agent_id": seed.agents["beta"], "name": "beta", "executions": 4},
            {"agent_id": seed.agents["alpha"], "name": "alpha", "executions": 3},
        ],
        "errors": [{"error_type": "Timeout", "count": 2}, {"error_type": None, "count": 1}],
    }


async def test_timeseries_zero_fills_hours(client: AsyncClient, owner: Member, seed: Seed) -> None:
    result = await data(client, owner, "timeseries", **seed.window)
    assert [item["bucket_start"] for item in result] == [
        iso(seed.day + timedelta(hours=hour)) for hour in range(24)
    ]
    empty: dict[str, object] = {
        "executions": 0,
        "failed": 0,
        "cost_usd": "0.000000",
        "unknown_cost_executions": 0,
        "total_tokens": 0,
    }
    filled: dict[int, dict[str, object]] = {
        1: {"executions": 2, "cost_usd": "0.030000", "total_tokens": 450},
        3: {
            "executions": 2,
            "failed": 2,
            "cost_usd": "0.005000",
            "unknown_cost_executions": 2,
            "total_tokens": 10,
        },
        5: {"executions": 2},
        6: {"executions": 1, "failed": 1, "cost_usd": "0.001000", "total_tokens": 10},
    }
    for hour, item in enumerate(result):
        assert {k: v for k, v in item.items() if k != "bucket_start"} == empty | filled.get(
            hour, {}
        ), hour
    assert sum(item["total_tokens"] for item in result) == 470


async def test_costs(client: AsyncClient, owner: Member, seed: Seed) -> None:
    result = await data(client, owner, "costs", **seed.window)
    assert result == {
        "cost_usd": "0.036000",
        "unknown_cost_executions": 2,
        "by_agent": [
            {
                "agent_id": seed.agents["alpha"],
                "name": "alpha",
                "cost_usd": "0.035000",
                "executions": 3,
            },
            {
                "agent_id": seed.agents["beta"],
                "name": "beta",
                "cost_usd": "0.001000",
                "executions": 4,
            },
        ],
        "by_provider": [
            {"provider": "openai", "cost_usd": "0.031000", "calls": 3},
            {"provider": "custom", "cost_usd": "0.005000", "calls": 1},
            {"provider": "anthropic", "cost_usd": "0.000000", "calls": 2},
        ],
        "by_model": [
            {
                "provider": "openai",
                "model": "gpt-4o",
                "cost_usd": "0.031000",
                "calls": 3,
                "unknown_cost_calls": 0,
            },
            {
                "provider": "custom",
                "model": "m1",
                "cost_usd": "0.005000",
                "calls": 1,
                "unknown_cost_calls": 0,
            },
            {
                "provider": "anthropic",
                "model": "claude-x",
                "cost_usd": "0.000000",
                "calls": 2,
                "unknown_cost_calls": 2,
            },
        ],
        "unknown_price_share": 0.2,
    }


async def test_latency(client: AsyncClient, owner: Member, seed: Seed) -> None:
    result = await data(client, owner, "latency", **seed.window)
    counts = [1, 0, 1, 0, 2, 0, 0, 0, 0, 0, 1]
    assert result["executions"] == {
        "histogram": [{"le": le, "count": n} for le, n in zip(HISTOGRAM, counts, strict=True)],
        "p50": 1200.0,
        "p90": pytest.approx(240800.0),
        "p95": pytest.approx(320400.0),
        "p99": pytest.approx(384080.0),
    }
    assert result["by_span_kind"] == [
        {
            "kind": "llm_call",
            "count": 5,
            "p50": 300.0,
            "p95": pytest.approx(980.0),
            "p99": pytest.approx(996.0),
        },
        {"kind": "tool_call", "count": 1, "p50": 50.0, "p95": 50.0, "p99": 50.0},
    ]


async def test_llm(client: AsyncClient, owner: Member, seed: Seed) -> None:
    result = await data(client, owner, "llm", **seed.window)
    assert result == [
        {
            "provider": "openai",
            "model": "gpt-4o",
            "calls": 3,
            "errors": 0,
            "error_rate": 0.0,
            "input_tokens": 305,
            "output_tokens": 155,
            "total_tokens": 460,
            "avg_latency_ms": pytest.approx(1360 / 3),
            "p95_latency_ms": pytest.approx(930.0),
            "cost_usd": "0.031000",
            "unknown_cost_calls": 0,
        },
        {
            "provider": "anthropic",
            "model": "claude-x",
            "calls": 2,
            "errors": 1,
            "error_rate": 0.5,
            "input_tokens": 10,
            "output_tokens": 0,
            "total_tokens": 10,
            "avg_latency_ms": 900.0,
            "p95_latency_ms": 900.0,
            "cost_usd": "0.000000",
            "unknown_cost_calls": 2,
        },
        {
            "provider": "custom",
            "model": "m1",
            "calls": 1,
            "errors": 0,
            "error_rate": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "avg_latency_ms": 100.0,
            "p95_latency_ms": 100.0,
            "cost_usd": "0.005000",
            "unknown_cost_calls": 0,
        },
    ]


async def test_empty_tenant_gives_zeros_and_nulls(client: AsyncClient, owner: Member) -> None:
    results = {route: await data(client, owner, route) for route in ROUTES}
    assert results["overview"] == {
        "executions": 0,
        "by_status": dict.fromkeys(("PENDING", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"), 0),
        "success_rate": None,
        "avg_duration_ms": None,
        "p95_duration_ms": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_usd": "0.000000",
        "unknown_cost_executions": 0,
        "top_agents": [],
        "errors": [],
    }
    # The default seven days are over two, so buckets are days: eight unless now is midnight.
    assert len(results["timeseries"]) in {7, 8}
    assert {item["executions"] for item in results["timeseries"]} == {0}
    assert results["costs"] == {
        "cost_usd": "0.000000",
        "unknown_cost_executions": 0,
        "by_agent": [],
        "by_provider": [],
        "by_model": [],
        "unknown_price_share": None,
    }
    assert results["latency"] == {
        "executions": {
            "histogram": [{"le": le, "count": 0} for le in HISTOGRAM],
            "p50": None,
            "p90": None,
            "p95": None,
            "p99": None,
        },
        "by_span_kind": [],
    }
    assert results["llm"] == []
