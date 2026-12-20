"""POST /workflows/{id}/runs: validation, tenants, roles, broker, quotas and the enqueue."""

import asyncio
import contextlib
import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from structlog.testing import capture_logs

from agentops_server.core.ids import uuid7
from agentops_server.modules.runtime import quotas, service
from agentops_server.modules.runtime.definition import InputSchema, check_input
from agentops_server.modules.runtime.queue import RUN_WORKFLOW
from agentops_server.modules.runtime.quotas import (
    MAX_CONCURRENT_RUNS,
    MAX_COST_USD_PER_DAY,
    MAX_TOKENS_PER_DAY,
    Quotas,
    day_start,
)
from tests.agents.conftest import api_key
from tests.conftest import FakeClock, bearer, new_client, register_user
from tests.executions.conftest import stored_blobs
from tests.runtime.definitions import FAKE_STRIPE, definition, llm
from tests.runtime.runs import API, FakeProducer, create_workflow, post_run, start_run
from tests.tenants.conftest import AddMember, Member

TYPED = {
    "properties": {
        "query": {"type": "string"},
        "limit": {"type": "integer"},
        "ratio": {"type": "number"},
        "deep": {"type": "boolean"},
    },
    "required": ["query"],
}


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


@pytest.fixture
async def workflow(client: AsyncClient, owner: Member) -> dict[str, Any]:
    return await create_workflow(client, owner, definition(input_schema=TYPED))


def _code(response: Response) -> str:
    code: str = response.json()["type"].rsplit("/", 1)[-1]
    return code


async def _count(admin: AsyncConnection) -> int:
    count = await admin.scalar(text("SELECT count(*) FROM executions"))
    await admin.rollback()
    return int(count)


async def _quotas(client: AsyncClient, owner: Member, **quotas: Any) -> None:
    response = await client.patch(f"{API}/tenant", headers=owner.headers, json={"quotas": quotas})
    assert response.status_code == 200, response.text


async def test_creates_pending_and_enqueues_after_commit(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    *,
    producer: FakeProducer,
    admin: AsyncConnection,
    clock: FakeClock,
) -> None:
    seen: list[str] = []

    async def committed(args: list[str]) -> None:
        # Another connection already sees the row when the message goes out.
        status = await admin.scalar(
            text("SELECT status FROM executions WHERE id = :id"), {"id": args[1]}
        )
        await admin.rollback()
        seen.append(status)

    producer.on_send = committed
    data = await start_run(client, owner, workflow["id"], {"query": "agentops", "limit": 3})
    assert seen == ["PENDING"]
    assert data["status"] == "PENDING"
    assert data["workflow_id"] == workflow["id"]
    assert (data["origin"], data["name"]) == ("runtime", "research")
    assert data["metadata"] == {"workflow_version": 1}
    assert data["agent_id"] == workflow["agent_id"]
    assert data["started_at"] is None
    assert len(data["trace_id"]) == 32
    assert {"id", "created_at"} <= data.keys()
    assert producer.sent == [(RUN_WORKFLOW, [owner.tenant_id, data["id"]], 120 + 30)]
    got = await client.get(f"{API}/executions/{data['id']}", headers=owner.headers)
    assert got.json()["data"]["input"] == {"query": "agentops", "limit": 3}
    last_event = await admin.scalar(
        text("SELECT last_event_at FROM executions WHERE id = :id"), {"id": data["id"]}
    )
    await admin.rollback()
    assert last_event == clock.now


async def test_input_is_redacted_and_encrypted(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    producer: FakeProducer,
    admin: AsyncConnection,
) -> None:
    data = await start_run(client, owner, workflow["id"], {"query": f"use {FAKE_STRIPE}"})
    got = await client.get(f"{API}/executions/{data['id']}", headers=owner.headers)
    stored = got.json()["data"]["input"]["query"]
    assert FAKE_STRIPE not in stored
    assert "REDACTED" in stored
    assert FAKE_STRIPE.encode() not in await stored_blobs(admin)
    # The message carries the two ids only, never the input.
    assert FAKE_STRIPE not in json.dumps(producer.sent)


async def test_time_limit_follows_deadline(
    client: AsyncClient, owner: Member, producer: FakeProducer
) -> None:
    created = await create_workflow(client, owner, definition(deadline_s=7))
    await start_run(client, owner, created["id"], {"query": "q"})
    assert producer.sent[0][2] == 37


@pytest.mark.parametrize(
    ("run_input", "path"),
    [
        ({}, "input.query: required"),
        ({"query": 1}, "input.query: must be a string"),
        ({"query": "q", "limit": True}, "input.limit: must be an integer"),
        ({"query": "q", "limit": "5"}, "input.limit: must be an integer"),
        ({"query": "q", "limit": 1.5}, "input.limit: must be an integer"),
        ({"query": "q", "ratio": False}, "input.ratio: must be a finite number"),
        ({"query": "q", "ratio": "0.5"}, "input.ratio: must be a finite number"),
        ({"query": "q", "deep": 1}, "input.deep: must be a boolean"),
        ({"query": "q" * 16385}, "input.query: must be a string of at most 16384"),
        ({"query": "q", "sk_secret_name": 1}, "input: unknown property"),
    ],
)
async def test_input_validation(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    *,
    producer: FakeProducer,
    admin: AsyncConnection,
    run_input: dict[str, Any],
    path: str,
) -> None:
    response = await post_run(client, owner.headers, workflow["id"], run_input)
    assert response.status_code == 422, response.text
    assert _code(response) == "validation"
    assert response.json()["detail"].startswith(path)
    assert "sk_secret_name" not in response.text
    assert "qqqq" not in response.text
    assert await _count(admin) == 0
    assert producer.sent == []


async def test_numbers_accept_integers_and_refuse_nan(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    await start_run(client, owner, workflow["id"], {"query": "q", "ratio": 2})
    await start_run(client, owner, workflow["id"], {"query": "q", "ratio": 0.25})
    for raw in ("NaN", "Infinity", "-Infinity"):
        body = '{"input": {"query": "q", "ratio": ' + raw + "}}"
        response = await client.post(
            f"{API}/workflows/{workflow['id']}/runs",
            headers={**owner.headers, "content-type": "application/json"},
            content=body,
        )
        assert response.status_code == 422, raw


async def test_body_shapes(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    open_workflow = await create_workflow(
        client, owner, definition(llm(prompt="hello"), input_schema={})
    )
    # No body at all means an empty input.
    assert (await post_run(client, owner.headers, open_workflow["id"])).status_code == 202
    for body in ({"input": [1]}, {"input": "x"}, {"input": {}, "extra": 1}, [1]):
        response = await client.post(
            f"{API}/workflows/{workflow['id']}/runs", headers=owner.headers, json=body
        )
        assert response.status_code == 422, body
    missing = await post_run(client, owner.headers, workflow["id"])
    assert missing.json()["detail"] == "input.query: required"


async def test_input_too_large_after_redaction(
    client: AsyncClient, owner: Member, producer: FakeProducer
) -> None:
    properties = {f"p{n}": {"type": "string"} for n in range(20)}
    created = await create_workflow(
        client, owner, definition(llm(prompt="$p0"), input_schema={"properties": properties})
    )
    response = await post_run(
        client, owner.headers, created["id"], dict.fromkeys(properties, "x" * 16384)
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "input must be at most 262144 bytes as JSON"


async def test_unknown_or_foreign_workflow_gets_404(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    registered = await register_user(client, email="b@example.com", tenant_name="Beta")
    stranger = bearer(registered["access_token"])
    assert (await post_run(client, stranger, workflow["id"], {"query": "q"})).status_code == 404
    assert (await post_run(client, owner.headers, str(uuid7()), {"query": "q"})).status_code == 404
    assert producer.sent == []


async def test_roles(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    workflow: dict[str, Any],
    producer: FakeProducer,
) -> None:
    viewer = await add_member("viewer")
    member = await add_member("member")
    assert (
        await post_run(client, viewer.headers, workflow["id"], {"query": "q"})
    ).status_code == 403
    assert (
        await post_run(client, member.headers, workflow["id"], {"query": "q"})
    ).status_code == 202
    for scopes in (["read"], ["ingest", "read"]):
        key = await api_key(client, owner, scopes)
        assert (await post_run(client, key, workflow["id"], {"query": "q"})).status_code == 403


async def test_without_broker_gets_503(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    admin: AsyncConnection,
) -> None:
    assert app.state.settings.celery_broker_url is None
    response = await post_run(client, owner.headers, workflow["id"], {"query": "q"})
    assert response.status_code == 503
    assert _code(response) == "runtime_unavailable"
    assert await _count(admin) == 0
    assert getattr(app.state, "run_producer", None) is None


async def test_enqueue_failure_still_answers_202(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    producer.fail = ConnectionError(f"broker refused {FAKE_STRIPE}")
    with capture_logs() as logs:
        data = await start_run(client, owner, workflow["id"], {"query": "q"})
    failures = [entry for entry in logs if entry["event"] == "runtime_enqueue_failed"]
    assert failures == [
        {
            "event": "runtime_enqueue_failed",
            "log_level": "warning",
            "execution_id": data["id"],
            "error": "ConnectionError",
        }
    ]
    assert FAKE_STRIPE not in repr(logs)
    assert data["status"] == "PENDING"


def test_quota_defaults() -> None:
    assert Quotas.of({}) == Quotas(MAX_CONCURRENT_RUNS, MAX_TOKENS_PER_DAY, MAX_COST_USD_PER_DAY)
    assert (
        5,
        1_000_000,
        Decimal(10),
    ) == (MAX_CONCURRENT_RUNS, MAX_TOKENS_PER_DAY, MAX_COST_USD_PER_DAY)
    assert Quotas.of(None) == Quotas.of({"max_tokens_per_day": None})
    stored = {"max_concurrent_runs": 2, "max_tokens_per_day": 9, "max_cost_usd_per_day": "0.5"}
    assert Quotas.of(stored) == Quotas(2, 9, Decimal("0.5"))


async def test_default_concurrency_quota(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    producer: FakeProducer,
    admin: AsyncConnection,
) -> None:
    for _ in range(MAX_CONCURRENT_RUNS):
        await start_run(client, owner, workflow["id"], {"query": "q"})
    refused = await post_run(client, owner.headers, workflow["id"], {"query": "q"})
    assert refused.status_code == 429
    assert _code(refused) == "quota_exceeded"
    assert refused.json()["detail"] == "concurrent_runs"
    assert await _count(admin) == MAX_CONCURRENT_RUNS
    # A run that ended frees its slot.
    await admin.execute(
        text(
            "UPDATE executions SET status = 'COMPLETED'"
            " WHERE id = (SELECT id FROM executions ORDER BY id LIMIT 1)"
        )
    )
    await admin.commit()
    await start_run(client, owner, workflow["id"], {"query": "q"})


async def test_tenant_concurrency_quota(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    await _quotas(client, owner, max_concurrent_runs=1)
    await start_run(client, owner, workflow["id"], {"query": "q"})
    refused = await post_run(client, owner.headers, workflow["id"], {"query": "q"})
    assert (refused.status_code, refused.json()["detail"]) == (429, "concurrent_runs")


async def _spent(
    admin: AsyncConnection, execution_id: str, *, tokens: int, cost: str, days_ago: int = 0
) -> None:
    await admin.execute(
        text(
            "UPDATE executions SET status = 'COMPLETED', total_tokens = :tokens, cost_usd = :cost,"
            " created_at = created_at - make_interval(days => :days), ended_at = created_at"
            " - make_interval(days => :days) WHERE id = :id"
        ),
        {"tokens": tokens, "cost": Decimal(cost), "days": days_ago, "id": execution_id},
    )
    await admin.commit()


@pytest.mark.parametrize(
    ("quotas", "tokens", "cost", "refused"),
    [
        ({}, MAX_TOKENS_PER_DAY, "0", "tokens_per_day"),
        ({}, 0, "10", "cost_usd_per_day"),
        ({"max_tokens_per_day": 100}, 100, "0", "tokens_per_day"),
        ({"max_cost_usd_per_day": "0.5"}, 0, "0.5", "cost_usd_per_day"),
        ({"max_tokens_per_day": 100}, 99, "0", None),
        ({"max_cost_usd_per_day": "0.5"}, 0, "0.499999", None),
    ],
)
async def test_daily_quotas(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    *,
    producer: FakeProducer,
    admin: AsyncConnection,
    quotas: dict[str, Any],
    tokens: int,
    cost: str,
    refused: str | None,
) -> None:
    if quotas:
        await _quotas(client, owner, **quotas)
    first = await start_run(client, owner, workflow["id"], {"query": "q"})
    await _spent(admin, first["id"], tokens=tokens, cost=cost)
    response = await post_run(client, owner.headers, workflow["id"], {"query": "q"})
    if refused is None:
        assert response.status_code == 202, response.text
    else:
        assert response.status_code == 429
        assert response.json()["detail"] == refused
        assert await _count(admin) == 1


async def test_yesterday_and_sdk_usage_do_not_count(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    producer: FakeProducer,
    admin: AsyncConnection,
) -> None:
    await _quotas(client, owner, max_tokens_per_day=100)
    first = await start_run(client, owner, workflow["id"], {"query": "q"})
    await _spent(admin, first["id"], tokens=10_000, cost="100", days_ago=1)
    await admin.execute(
        text(
            "INSERT INTO executions (id, tenant_id, agent_id, trace_id, origin, status,"
            " total_tokens, cost_usd) VALUES (:id, :t, :a, :trace, 'sdk', 'RUNNING', 10000, 100)"
        ),
        {"id": uuid7(), "t": owner.tenant_id, "a": workflow["agent_id"], "trace": uuid7().hex},
    )
    await admin.commit()
    await start_run(client, owner, workflow["id"], {"query": "q"})


async def test_deleting_runs_cannot_reset_daily_quotas(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    *,
    producer: FakeProducer,
    admin: AsyncConnection,
    add_member: AddMember,
) -> None:
    await _quotas(client, owner, max_tokens_per_day=100)
    spent = await start_run(client, owner, workflow["id"], {"query": "q"})
    await _spent(admin, spent["id"], tokens=100, cost="0")
    tenant_admin = await add_member("admin")
    # An admin cannot raise the owner's quota, so deleting today's runs must not lower usage.
    deleted = await client.delete(f"{API}/executions/{spent['id']}", headers=tenant_admin.headers)
    assert (deleted.status_code, _code(deleted)) == (409, "counted_in_quota")
    refused = await post_run(client, tenant_admin.headers, workflow["id"], {"query": "q"})
    assert (refused.status_code, refused.json()["detail"]) == (429, "tokens_per_day")
    # Open runs count too; a run that ended before today no longer does.
    await _quotas(client, owner, max_tokens_per_day=1000)
    running = await start_run(client, owner, workflow["id"], {"query": "q"})
    path = f"{API}/executions/{running['id']}"
    assert (await client.delete(path, headers=tenant_admin.headers)).status_code == 409
    await _spent(admin, spent["id"], tokens=100, cost="0", days_ago=1)
    path = f"{API}/executions/{spent['id']}"
    assert (await client.delete(path, headers=tenant_admin.headers)).status_code == 204
    assert await _count(admin) == 1


async def test_concurrent_posts_race_the_concurrency_quota(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    *,
    workflow: dict[str, Any],
    producer: FakeProducer,
    admin: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first run also creates the tenant's data key, which would serialise the two below.
    await _quotas(client, owner, max_concurrent_runs=2)
    await start_run(client, owner, workflow["id"], {"query": "q"})
    real_usage = quotas.usage
    counted: list[None] = []
    both = asyncio.Event()

    async def usage_then_wait(*args: Any) -> Any:
        # Without the lock both requests count one open run here and both insert.
        used = await real_usage(*args)
        counted.append(None)
        if len(counted) == 2:
            both.set()
        # With the lock the other request cannot count yet, so stop waiting after a moment.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 1)
        return used

    monkeypatch.setattr(service, "usage", usage_then_wait)
    clients = [new_client(app) for _ in range(2)]
    try:
        responses = await asyncio.gather(
            *(post_run(c, owner.headers, workflow["id"], {"query": "q"}) for c in clients)
        )
    finally:
        for c in clients:
            await c.aclose()
    assert sorted(r.status_code for r in responses) == [202, 429]
    assert await _count(admin) == 2
    assert len(producer.sent) == 2


def test_check_input_unit() -> None:
    schema = InputSchema.model_validate({"properties": {"n": {"type": "number"}}})
    check_input(schema, {})
    check_input(schema, {"n": 10**30})
    with pytest.raises(Exception, match="finite"):
        check_input(schema, {"n": float("inf")})


async def test_cancel_works_on_pending_runs(
    client: AsyncClient, owner: Member, workflow: dict[str, Any], producer: FakeProducer
) -> None:
    data = await start_run(client, owner, workflow["id"], {"query": "q"})
    cancelled = await client.post(f"{API}/executions/{data['id']}/cancel", headers=owner.headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "CANCELLED"


async def test_quota_window_is_the_utc_day(
    client: AsyncClient,
    owner: Member,
    workflow: dict[str, Any],
    *,
    producer: FakeProducer,
    admin: AsyncConnection,
    clock: FakeClock,
) -> None:
    await _quotas(client, owner, max_tokens_per_day=100)
    first = await start_run(client, owner, workflow["id"], {"query": "q"})
    midnight = day_start(clock.now)
    await _spent(admin, first["id"], tokens=500, cost="0")
    # A finished run counts on the day it ended.
    for ended_at, expected in ((midnight - timedelta(microseconds=1), 202), (midnight, 429)):
        await admin.execute(
            text("UPDATE executions SET created_at = :at, ended_at = :at WHERE id = :id"),
            {"at": ended_at, "id": first["id"]},
        )
        await admin.commit()
        response = await post_run(client, owner.headers, workflow["id"], {"query": "q"})
        assert response.status_code == expected
        await admin.execute(
            text("UPDATE executions SET status = 'CANCELLED' WHERE id != :id"), {"id": first["id"]}
        )
        await admin.commit()
