"""GET /executions: every filter, the three sort orders and keyset pagination."""

import base64
import json
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from tests.conftest import FakeClock
from tests.executions.conftest import EXECUTIONS, T0, ingest, span, span_id, start
from tests.tenants.conftest import Member

WINDOW = {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"}


def _cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([raw, str(uuid7())]).encode()).decode()


def _at(clock: FakeClock, seconds: float = 0) -> str:
    return (clock.now + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


async def _names(client: AsyncClient, owner: Member, **params: Any) -> list[str]:
    response = await client.get(EXECUTIONS, headers=owner.headers, params=params)
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["data"]]


async def _all_pages(
    client: AsyncClient, owner: Member, *, limit: int = 2, **params: Any
) -> list[str]:
    names, cursor = [], None
    while True:
        response = await client.get(
            EXECUTIONS,
            headers=owner.headers,
            params={**params, "limit": limit, **({"cursor": cursor} if cursor else {})},
        )
        assert response.status_code == 200, response.text
        names += [item["name"] for item in response.json()["data"]]
        cursor = response.json()["meta"]["next_cursor"]
        if cursor is None:
            return names


@pytest.fixture
async def world(
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    clock: FakeClock,
    admin: AsyncConnection,
) -> dict[str, Any]:
    """Five executions one minute apart: names e1 (oldest) to e5, plus a demo one."""
    created: dict[str, Any] = {}
    plans = [
        ("e1", "alpha", "COMPLETED", 3000, 0.5, {"env": "dev", "team": "a"}),
        ("e2", "alpha", "FAILED", 1000, None, {"env": "prod"}),
        ("e3", "beta", "RUNNING", None, 2.0, {"env": "dev"}),
        ("e4", "beta", "COMPLETED", 3000, 0.25, {}),
        ("e_%", "alpha", "COMPLETED", 0, 0.5, {}),
    ]
    for name, agent, status, ms, cost, metadata in plans:
        clock.advance(60)
        item = await start(
            client, ingest_key, name=name, agent_name=agent, metadata=metadata, started_at=T0
        )
        llm: dict[str, Any] = {
            "kind": "llm_call",
            "attributes": {"gen_ai.system": agent, "gen_ai.request.model": f"m-{name}"},
        }
        usage: dict[str, Any] = {"usage": {"cost_usd": cost}} if cost is not None else {}
        items: list[Any] = [span(item["trace_id"], span_id(), **llm, **usage)]
        if ms is not None:
            ended = f"2026-12-03T10:15:0{ms // 1000}Z"
            items.append(
                {
                    "type": "completion",
                    "trace_id": item["trace_id"],
                    "status": status,
                    "ended_at": ended,
                }
            )
        assert (await ingest(client, ingest_key, items))["accepted"] == len(items)
        created[name] = item
    await admin.execute(
        text(
            "INSERT INTO executions (id, tenant_id, agent_id, trace_id, origin, name, status,"
            " created_at) VALUES (:id, :t, :a, :trace, 'demo', 'demo', 'PENDING', :at)"
        ),
        {
            "id": uuid7(),
            "t": owner.tenant_id,
            "a": created["e1"]["agent_id"],
            "trace": "0" * 32,
            "at": clock.now.replace(year=2025),
        },
    )
    await admin.commit()
    return created


async def test_default_order_and_pages(
    client: AsyncClient, owner: Member, world: dict[str, Any]
) -> None:
    expected = ["e_%", "e4", "e3", "e2", "e1", "demo"]
    assert await _names(client, owner) == expected
    assert await _all_pages(client, owner) == expected
    response = await client.get(EXECUTIONS, headers=owner.headers, params={"limit": 6})
    assert response.json()["meta"] == {"next_cursor": None, "limit": 6}


async def test_filters(
    client: AsyncClient, owner: Member, world: dict[str, Any], clock: FakeClock
) -> None:
    alpha = world["e1"]["agent_id"]
    cases: list[tuple[dict[str, Any], list[str]]] = [
        ({"agent_id": alpha}, ["e_%", "e2", "e1", "demo"]),
        ({"agent_id": str(uuid7())}, []),
        ({"status": "COMPLETED"}, ["e_%", "e4", "e1"]),
        ({"status": "RUNNING"}, ["e3"]),
        ({"origin": "demo"}, ["demo"]),
        ({"origin": "sdk", "status": "FAILED"}, ["e2"]),
        ({"has_error": "true"}, ["e2"]),
        ({"has_error": "false", "origin": "sdk"}, ["e_%", "e4", "e3", "e1"]),
        ({"min_duration_ms": 2000}, ["e4", "e1"]),
        ({"min_duration_ms": 0, "agent_id": alpha}, ["e_%", "e2", "e1"]),
        ({"metadata": '{"env": "dev"}'}, ["e3", "e1"]),
        ({"metadata": '{"env": "dev", "team": "a"}'}, ["e1"]),
        ({"metadata": "{}"}, ["e_%", "e4", "e3", "e2", "e1", "demo"]),
        ({"q": "e"}, ["e_%", "e4", "e3", "e2", "e1"]),
        ({"q": "e_"}, ["e_%"]),
        ({"q": "e_%"}, ["e_%"]),
        ({"q": "E"}, []),
        ({"provider": " ALPHA "}, ["e_%", "e2", "e1"]),
        ({"provider": "beta", "model": "m-e3"}, ["e3"]),
        ({"model": "m-e4"}, ["e4"]),
        ({"from": _at(clock, -150), "to": _at(clock, -30)}, ["e4", "e3"]),
        ({"from": _at(clock, -60)}, ["e_%", "e4"]),
        ({"to": _at(clock, -240)}, ["demo"]),
        ({"to": _at(clock, -239)}, ["e1", "demo"]),
    ]
    for params, expected in cases:
        assert await _names(client, owner, **params) == expected, params


async def test_sort_by_duration_and_cost(
    client: AsyncClient, owner: Member, world: dict[str, Any], clock: FakeClock
) -> None:
    window: dict[str, Any] = {"from": _at(clock, -3600), "to": _at(clock, 1)}
    by_duration = ["e4", "e1", "e2", "e_%", "e3"]
    assert await _names(client, owner, sort="duration_ms", **window) == by_duration
    assert await _all_pages(client, owner, sort="duration_ms", **window) == by_duration
    by_cost = ["e3", "e_%", "e1", "e4", "e2"]
    assert await _names(client, owner, sort="cost_usd", **window) == by_cost
    assert await _all_pages(client, owner, sort="cost_usd", **window) == by_cost
    filtered = await _all_pages(client, owner, sort="cost_usd", status="COMPLETED", **window)
    assert filtered == ["e_%", "e1", "e4"]
    await start(client, owner.headers, name="open")
    one_by_one = await _all_pages(client, owner, limit=1, sort="duration_ms", **window)
    assert one_by_one == [*by_duration[:-1], "open", "e3"]


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "not-a-cursor"},
        {"cursor": base64.urlsafe_b64encode(b'["x", "y"]').decode()},
        {"cursor": base64.urlsafe_b64encode(b'["2026-01-01T00:00:00", "nope"]').decode()},
        {
            "sort": "duration_ms",
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-02-01T00:00:00Z",
            "cursor": base64.urlsafe_b64encode(
                b'["1.5", "01a25248-7aaf-7550-93c0-6e60717c977f"]'
            ).decode(),
        },
        {
            "sort": "cost_usd",
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-02-01T00:00:00Z",
            "cursor": base64.urlsafe_b64encode(
                b'["NaN", "01a25248-7aaf-7550-93c0-6e60717c977f"]'
            ).decode(),
        },
        {
            "sort": "cost_usd",
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-02-01T00:00:00Z",
            "cursor": base64.urlsafe_b64encode(
                b'[1, "01a25248-7aaf-7550-93c0-6e60717c977f"]'
            ).decode(),
        },
        {
            "sort": "cost_usd",
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-02-01T00:00:00Z",
            "cursor": base64.urlsafe_b64encode(b"{}").decode(),
        },
        {"sort": "duration_ms"},
        {"sort": "cost_usd", "from": "2026-01-01T00:00:00Z", "to": "2026-06-01T00:00:00Z"},
        {"sort": "name"},
        {"from": "2026-02-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
        {"from": "2024-01-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
        {"from": "2026-01-01T00:00:00"},
        {"metadata": "[1]"},
        {"metadata": "{bad"},
        {"status": "DONE"},
        {"origin": "ui"},
        {"q": "a\x00"},
        {"q": ""},
        {"limit": 0},
        {"limit": 201},
        {"min_duration_ms": -1},
        {"unknown": 1},
        {"metadata": '{"a": "\\u0000"}'},
        {"metadata": '{"a": "\\ud800"}'},
        {"metadata": '{"a": NaN}'},
        *(
            {"sort": sort, **WINDOW, "cursor": _cursor(raw)}
            for sort, raw in [
                ("duration_ms", "99999999999999"),
                ("duration_ms", "-1"),
                ("cost_usd", "1e999999999"),
                ("cost_usd", "123456789012345678901234567890"),
                ("cost_usd", "-1"),
                ("cost_usd", "1e-999999999"),
                ("cost_usd", "0.0000001"),
            ]
        ),
    ],
)
async def test_invalid_queries_are_422(
    client: AsyncClient, owner: Member, params: dict[str, Any]
) -> None:
    response = await client.get(EXECUTIONS, headers=owner.headers, params=params)
    assert response.status_code == 422, (params, response.text)


@pytest.mark.parametrize("raw", ["0E-999999999", "0E+999999"])
async def test_zero_cost_cursor_with_a_huge_exponent(
    client: AsyncClient, owner: Member, raw: str
) -> None:
    params = {"sort": "cost_usd", **WINDOW, "cursor": _cursor(raw)}
    response = await client.get(EXECUTIONS, headers=owner.headers, params=params)
    assert response.status_code == 200, response.text
