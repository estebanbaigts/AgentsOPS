"""The /executions endpoints through the HTTP API: create, read, complete, cancel, delete."""

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from tests.agents.conftest import AGENTS, create_agent, with_stats
from tests.conftest import FakeClock, new_client, wait_for_lock_waiter
from tests.executions.conftest import (
    EXECUTIONS,
    T0,
    T2,
    get,
    ingest,
    span,
    span_id,
    start,
    trace_id,
)
from tests.tenants.conftest import AddMember, Member

SUMMARY_KEYS = {
    "id",
    "agent_id",
    "workflow_id",
    "trace_id",
    "origin",
    "name",
    "status",
    "metadata",
    "started_at",
    "ended_at",
    "last_event_at",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_usd",
    "cost_complete",
    "span_count",
    "error_type",
    "created_at",
}


def _at(clock: FakeClock) -> str:
    return clock.now.isoformat().replace("+00:00", "Z")


async def _agents(admin: AsyncConnection) -> list[tuple[str, str]]:
    rows = (await admin.execute(text("SELECT name, source FROM agents ORDER BY name"))).all()
    await admin.rollback()
    return [(row.name, row.source) for row in rows]


async def test_create_and_replay(
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    clock: FakeClock,
    admin: AsyncConnection,
) -> None:
    trace = trace_id()
    body: dict[str, Any] = {
        "trace_id": trace,
        "agent_name": " research-agent ",
        "name": "nightly-run",
    }
    created = await start(client, ingest_key, input={"q": "x"}, metadata={"env": "dev"}, **body)
    assert set(created) == SUMMARY_KEYS
    assert (created["trace_id"], created["origin"], created["status"]) == (trace, "sdk", "RUNNING")
    assert (created["name"], created["metadata"], created["workflow_id"]) == (
        "nightly-run",
        {"env": "dev"},
        None,
    )
    assert created["started_at"] == created["created_at"] == _at(clock)
    assert (created["span_count"], created["total_tokens"], created["cost_usd"]) == (
        0,
        0,
        "0.000000",
    )
    assert await _agents(admin) == [("research-agent", "sdk")]
    audit = (
        await admin.execute(text("SELECT action, actor_api_key_id, details FROM audit_logs"))
    ).all()
    await admin.rollback()
    assert [(row.action, row.details) for row in audit if row.action.startswith("agent")] == [
        ("agent.created", {"name": "research-agent", "source": "sdk"})
    ]

    clock.advance(5)
    replay = await start(client, ingest_key, expected=200, **body, input={"other": 1})
    assert replay == {key: created[key] for key in ("id", "trace_id", "status")}
    again = await start(client, owner.headers, expected=200, trace_id=trace, agent_name="else")
    assert again == created
    assert await _agents(admin) == [("research-agent", "sdk")]
    listed = (await client.get(EXECUTIONS, headers=owner.headers)).json()["data"]
    assert [item["id"] for item in listed] == [created["id"]]


async def test_create_defaults(client: AsyncClient, owner: Member) -> None:
    agent = await create_agent(client, owner, name="ui agent")
    created = await start(client, owner.headers, agent_id=agent["id"], trace_id=None)
    assert len(created["trace_id"]) == 32
    assert created["agent_id"] == agent["id"]
    assert (created["metadata"], created["name"]) == ({}, None)
    started = await start(client, owner.headers, started_at="2026-12-03T11:15:00+01:00")
    assert started["started_at"] == "2026-12-03T10:15:00Z"
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["input"], detail["output"], detail["error_message"]) == (None, None, None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"agent_name": "a", "agent_id": "01a25248-7aaf-7550-93c0-6e60717c977f"},
        {"agent_name": ""},
        {"agent_name": "bad\x00name"},
        {"agent_name": "x" * 101},
        {"agent_name": "a", "trace_id": "ABCDEF0123456789ABCDEF0123456789"},
        {"agent_name": "a", "trace_id": "abc"},
        {"agent_name": "a", "origin": "runtime"},
        {"agent_name": "a", "status": "COMPLETED"},
        {"agent_name": "a", "metadata": []},
        {"agent_name": "a", "started_at": "2026-12-03T10:15:00"},
        {"agent_name": "a", "started_at": "0001-01-01T00:00:00+01:00"},
        {"agent_name": "a", "unknown": 1},
    ],
)
async def test_create_rejects_invalid_bodies(
    client: AsyncClient, owner: Member, body: dict[str, Any], admin: AsyncConnection
) -> None:
    response = await client.post(EXECUTIONS, headers=owner.headers, json=body)
    assert response.status_code == 422, response.text
    assert await _agents(admin) == []


async def test_unknown_agent_id_is_404(client: AsyncClient, owner: Member) -> None:
    response = await client.post(
        EXECUTIONS, headers=owner.headers, json={"agent_id": str(uuid7()), "trace_id": trace_id()}
    )
    assert response.status_code == 404


async def test_inactive_agent(client: AsyncClient, owner: Member) -> None:
    created = await start(client, owner.headers)
    agent_path = f"{AGENTS}/{created['agent_id']}"
    assert (await client.post(f"{agent_path}/deactivate", headers=owner.headers)).status_code == 200
    for body in ({"agent_name": "research-agent"}, {"agent_id": created["agent_id"]}):
        response = await client.post(
            EXECUTIONS, headers=owner.headers, json={**body, "trace_id": trace_id()}
        )
        assert response.status_code == 409
        assert response.json()["type"].endswith("/agent_inactive")
    # A replay returns the existing execution even though the agent is now inactive.
    replay = await start(client, owner.headers, expected=200, trace_id=created["trace_id"])
    assert replay["id"] == created["id"]


async def test_concurrent_creates_agree(
    client: AsyncClient, app: Any, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    trace = trace_id()
    clients = [new_client(app) for _ in range(6)]
    try:
        responses = await asyncio.gather(
            *(
                c.post(EXECUTIONS, headers=ingest_key, json={"trace_id": trace, "agent_name": "r"})
                for c in clients
            ),
            *(
                c.post(
                    EXECUTIONS,
                    headers=ingest_key,
                    json={"trace_id": trace_id(), "agent_name": "fresh"},
                )
                for c in clients
            ),
        )
    finally:
        for c in clients:
            await c.aclose()
    same = responses[:6]
    assert sorted(r.status_code for r in same) == [200] * 5 + [201]
    assert len({r.json()["data"]["id"] for r in same}) == 1
    assert {r.status_code for r in responses[6:]} == {201}
    assert len({r.json()["data"]["agent_id"] for r in responses[6:]}) == 1
    assert await _agents(admin) == [("fresh", "sdk"), ("r", "sdk")]
    count = await admin.scalar(
        text("SELECT count(*) FROM audit_logs WHERE action = 'agent.created'")
    )
    await admin.rollback()
    assert count == 2


async def test_create_loses_the_trace_race(
    client: AsyncClient, owner: Member, admin: AsyncConnection, migrator_engine: Any
) -> None:
    first = await start(client, owner.headers)
    trace, winner = trace_id(), uuid7()
    async with migrator_engine.connect() as racer:
        await racer.execute(
            text(
                "INSERT INTO executions (id, tenant_id, agent_id, trace_id, origin, status,"
                " created_at) VALUES (:id, :t, :a, :trace, 'sdk', 'RUNNING', now())"
            ),
            {
                "id": (winner := uuid7()),
                "t": owner.tenant_id,
                "a": first["agent_id"],
                "trace": trace,
            },
        )
        request = asyncio.create_task(start(client, owner.headers, expected=200, trace_id=trace))
        await wait_for_lock_waiter(admin)
        await racer.commit()
        assert (await request)["id"] == str(winner)


async def test_detail_decrypts_payloads(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], read_key: dict[str, str]
) -> None:
    payload = {"question": "why?", "nested": ["é", 1, None, {"x": True}]}
    created = await start(client, ingest_key, input=payload)
    path = f"{created['id']}/complete"
    done = await client.post(
        f"{EXECUTIONS}/{path}",
        headers=ingest_key,
        json={
            "status": "FAILED",
            "output": "partial",
            "error": {"type": "Timeout", "message": "slow"},
        },
    )
    assert done.status_code == 200, done.text
    for headers in (owner.headers, read_key):
        detail = (await get(client, headers, created["id"])).json()["data"]
        assert set(detail) == SUMMARY_KEYS | {"input", "output", "error_message"}
        assert (detail["input"], detail["output"]) == (payload, "partial")
        assert (detail["error_type"], detail["error_message"], detail["status"]) == (
            "Timeout",
            "slow",
            "FAILED",
        )
    listed = (await client.get(EXECUTIONS, headers=read_key)).json()["data"]
    assert set(listed[0]) == SUMMARY_KEYS


async def test_completion_semantics(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], clock: FakeClock
) -> None:
    """A member reads the summary back; an ingest key's view is covered with replays."""
    created = await start(client, ingest_key, started_at=T0)
    path = f"{EXECUTIONS}/{created['id']}/complete"
    clock.advance(30)
    first = await client.post(
        path, headers=owner.headers, json={"status": "COMPLETED", "ended_at": T2, "output": [1]}
    )
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert (data["status"], data["ended_at"], data["duration_ms"]) == ("COMPLETED", T2, 4000)
    assert data["last_event_at"] == _at(clock)

    clock.advance(30)
    same = await client.post(
        path, headers=owner.headers, json={"status": "COMPLETED", "output": [2]}
    )
    assert same.status_code == 200
    assert same.json()["data"]["ended_at"] == T2
    other = await client.post(path, headers=ingest_key, json={"status": "FAILED"})
    assert other.status_code == 409
    assert other.json()["type"].endswith("/already_terminal")
    for body in ({"status": "CANCELLED"}, {"status": "RUNNING"}, {}, {"status": "FAILED", "x": 1}):
        assert (await client.post(path, headers=ingest_key, json=body)).status_code == 422
    missing = await client.post(
        f"{EXECUTIONS}/{uuid7()}/complete", headers=ingest_key, json={"status": "COMPLETED"}
    )
    assert missing.status_code == 404


async def test_duration_is_clamped(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key, started_at="2000-01-01T00:00:00Z")
    done = await client.post(
        f"{EXECUTIONS}/{created['id']}/complete",
        headers=owner.headers,
        json={"status": "COMPLETED", "ended_at": "1999-01-01T00:00:00Z"},
    )
    assert done.json()["data"]["duration_ms"] == 0
    created = await start(client, ingest_key, started_at="2000-01-01T00:00:00Z")
    done = await client.post(
        f"{EXECUTIONS}/{created['id']}/complete",
        headers=owner.headers,
        json={"status": "COMPLETED", "ended_at": T2},
    )
    assert done.json()["data"]["duration_ms"] == 2**31 - 1


async def test_cancel(
    client: AsyncClient, owner: Member, add_member: AddMember, ingest_key: dict[str, str]
) -> None:
    member = await add_member("member")
    created = await start(client, ingest_key)
    path = f"{EXECUTIONS}/{created['id']}/cancel"
    assert (await client.post(path, headers=ingest_key)).status_code == 403
    first = await client.post(path, headers=member.headers)
    assert first.status_code == 200
    assert first.json()["data"]["status"] == "CANCELLED"
    again = await client.post(path, headers=owner.headers)
    assert (again.status_code, again.json()["data"]) == (200, first.json()["data"])
    completion = await client.post(
        f"{EXECUTIONS}/{created['id']}/complete", headers=ingest_key, json={"status": "COMPLETED"}
    )
    assert completion.status_code == 409

    done = await start(client, ingest_key)
    await client.post(
        f"{EXECUTIONS}/{done['id']}/complete", headers=ingest_key, json={"status": "COMPLETED"}
    )
    refused = await client.post(f"{EXECUTIONS}/{done['id']}/cancel", headers=owner.headers)
    assert refused.status_code == 409
    assert refused.json()["type"].endswith("/already_terminal")
    missing = await client.post(f"{EXECUTIONS}/{uuid7()}/cancel", headers=owner.headers)
    assert missing.status_code == 404


async def test_delete_is_audited_and_cascades(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
) -> None:
    member = await add_member("member")
    admin_user = await add_member("admin")
    created = await start(client, ingest_key, input={"secret": "payload"})
    other = await start(client, ingest_key)
    result = await ingest(
        client,
        ingest_key,
        [span(created["trace_id"], span_id()), span(other["trace_id"], span_id())],
    )
    assert result == {"accepted": 2, "rejected": []}
    path = f"{EXECUTIONS}/{created['id']}"
    for headers in (ingest_key, member.headers):
        assert (await client.delete(path, headers=headers)).status_code == 403
    deleted = await client.delete(path, headers=admin_user.headers)
    assert (deleted.status_code, deleted.content) == (204, b"")
    assert (await client.delete(path, headers=owner.headers)).status_code == 404
    assert (await get(client, owner.headers, created["id"])).status_code == 404
    counts = (
        await admin.execute(
            text(
                "SELECT (SELECT count(*) FROM executions) AS executions,"
                " (SELECT count(*) FROM spans) AS spans"
            )
        )
    ).one()
    rows = (
        await admin.execute(
            text(
                "SELECT actor_user_id::text, target_type, target_id, details FROM audit_logs"
                " WHERE action = 'execution.deleted'"
            )
        )
    ).all()
    await admin.rollback()
    assert (counts.executions, counts.spans) == (1, 1)
    assert [tuple(row) for row in rows] == [
        (admin_user.user_id, "execution", created["id"], {"trace_id": created["trace_id"]})
    ]


async def test_roles_and_scopes(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    ingest_key: dict[str, str],
    read_key: dict[str, str],
) -> None:
    viewer = await add_member("viewer")
    member = await add_member("member")
    created = await start(client, member.headers)
    path = f"{EXECUTIONS}/{created['id']}"
    for headers in (viewer.headers, read_key):
        refused = [
            await client.post(EXECUTIONS, headers=headers, json={"agent_name": "x"}),
            await client.post(f"{path}/events", headers=headers, json={"items": []}),
            await client.post(f"{path}/complete", headers=headers, json={"status": "COMPLETED"}),
            await client.post(f"{path}/cancel", headers=headers),
            await client.delete(path, headers=headers),
            await client.post("/api/v1/ingest", headers=headers, json={"items": []}),
        ]
        assert [r.status_code for r in refused] == [403] * 6
        for suffix in ("", "/events", "/trace"):
            assert (await client.get(f"{path}{suffix}", headers=headers)).status_code == 200
        assert (await client.get(EXECUTIONS, headers=headers)).status_code == 200
    for response in (
        await client.get(EXECUTIONS, headers=ingest_key),
        await client.get(path, headers=ingest_key),
        await client.get(f"{path}/trace", headers=ingest_key),
        await client.get(f"{path}/events", headers=ingest_key),
    ):
        assert response.status_code == 403
    assert (await client.get(EXECUTIONS)).status_code == 401
    assert (await client.get(path, headers=owner.headers)).json()["data"]["status"] == "RUNNING"


async def test_missing_execution_is_404(client: AsyncClient, owner: Member) -> None:
    path = f"{EXECUTIONS}/{uuid7()}"
    for response in (
        await client.get(path, headers=owner.headers),
        await client.get(f"{path}/events", headers=owner.headers),
        await client.get(f"{path}/trace", headers=owner.headers),
        await client.post(f"{path}/events", headers=owner.headers, json={"items": []}),
    ):
        assert response.status_code == 404
    assert (await client.get(f"{EXECUTIONS}/nope", headers=owner.headers)).status_code == 422


async def test_agent_stats(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], clock: FakeClock
) -> None:
    agent = await create_agent(client, owner, name="stats")
    path = f"{AGENTS}/{agent['id']}"
    assert (await client.get(path, headers=owner.headers)).json()["data"] == with_stats(agent)
    durations = {"COMPLETED": [1000, 3000], "FAILED": [2000]}
    for status, values in durations.items():
        for ms in values:
            created = await start(client, ingest_key, agent_id=agent["id"], started_at=T0)
            ended = f"2026-12-03T10:15:0{ms // 1000}Z"
            await ingest(
                client,
                ingest_key,
                [
                    span(
                        created["trace_id"],
                        span_id(),
                        kind="llm_call",
                        usage={"input_tokens": 1, "cost_usd": 0.25},
                    ),
                    {
                        "type": "completion",
                        "trace_id": created["trace_id"],
                        "status": status,
                        "ended_at": ended,
                    },
                ],
            )
    clock.advance(10)
    last = await start(client, ingest_key, agent_id=agent["id"])
    cancelled = await client.post(f"{EXECUTIONS}/{last['id']}/cancel", headers=owner.headers)
    assert cancelled.status_code == 200
    stats = (await client.get(path, headers=owner.headers)).json()["data"]["stats"]
    assert stats == {
        "executions": 4,
        "success_rate": 2 / 3,
        "last_execution_at": last["created_at"],
        "p50_duration_ms": 2000.0,
        "total_cost_usd": "0.750000",
    }


async def test_ingest_key_replay_reveals_nothing_else(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, owner.headers, name="payroll-run", metadata={"plan": "x"})
    body = {"trace_id": created["trace_id"], "agent_name": "anything"}
    replay = await start(client, ingest_key, expected=200, **body)
    assert replay == {"id": created["id"], "trace_id": created["trace_id"], "status": "RUNNING"}
    for _ in range(2):
        done = await client.post(
            f"{EXECUTIONS}/{created['id']}/complete", headers=ingest_key, json={"status": "FAILED"}
        )
        assert done.status_code == 200, done.text
        assert done.json()["data"] == {
            "id": created["id"],
            "trace_id": created["trace_id"],
            "status": "FAILED",
        }
