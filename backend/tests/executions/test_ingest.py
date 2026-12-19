"""/ingest and /executions/{id}/events: per item results, merge rules, totals and the trace."""

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from agentops_server.modules.executions import ingest as ingest_module
from agentops_server.modules.executions import service as service_module
from agentops_server.security.redaction import MARKER, MAX_FIELD_BYTES
from tests.agents.conftest import AGENTS
from tests.conftest import FakeClock, insert_workflow, new_client
from tests.executions.conftest import (
    EXECUTIONS,
    INGEST,
    SECRET,
    T0,
    T1,
    T2,
    get,
    ingest,
    span,
    span_id,
    spans_by_id,
    start,
    trace_id,
)
from tests.tenants.conftest import Member


def _execution(trace: str, **fields: Any) -> dict[str, Any]:
    return {"type": "execution", "trace_id": trace, "agent_name": "research-agent", **fields}


def _completion(trace: str, status: str = "COMPLETED", **fields: Any) -> dict[str, Any]:
    return {"type": "completion", "trace_id": trace, "status": status, **fields}


async def test_per_item_results(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], clock: FakeClock
) -> None:
    inactive = await start(client, owner.headers, agent_name="sleepy")
    deactivate = f"{AGENTS}/{inactive['agent_id']}/deactivate"
    assert (await client.post(deactivate, headers=owner.headers)).status_code == 200
    trace, sid = trace_id(), span_id()
    items: list[Any] = [
        _execution(trace, input={"q": 1}),
        span(trace, sid),
        span(trace_id(), span_id()),
        42,
        _execution(trace_id(), agent_name="sleepy"),
        _completion(trace),
        _completion(trace, "FAILED"),
        _completion(trace),
        span(trace, span_id(), kind="retry"),
        span(trace, span_id(), phase="end", end_time=None),
        {"type": "nope", "trace_id": trace},
        span(trace, span_id(), kind="execution"),
        _execution(trace_id(), agent_id=str(uuid7())),
        _execution(trace_id(), origin="demo"),
        span(trace, span_id(), start_time=T2, end_time=T0),
        _completion(trace_id()),
        {"type": "span", "trace_id": trace, "span_id": "sk-ant-api03-FAKEfakeFAKE"},
    ]
    result = await ingest(client, ingest_key, items)
    assert result["accepted"] == 5
    assert [(r["index"], r["code"]) for r in result["rejected"]] == [
        (2, "unknown_execution"),
        (3, "validation"),
        (4, "agent_inactive"),
        (6, "already_terminal"),
        (9, "validation"),
        (10, "validation"),
        (11, "validation"),
        (12, "validation"),
        (13, "validation"),
        (14, "validation"),
        (15, "unknown_execution"),
        (16, "validation"),
    ]
    assert all(isinstance(r["detail"], str) and r["detail"] for r in result["rejected"])
    assert "sk-ant" not in str(result)
    listed = (await client.get(EXECUTIONS, headers=owner.headers)).json()["data"]
    execution = next(item for item in listed if item["trace_id"] == trace)
    assert (execution["status"], execution["span_count"]) == ("COMPLETED", 2)
    assert len(listed) == 2


async def test_envelope_errors(client: AsyncClient, ingest_key: dict[str, str]) -> None:
    bodies: list[Any] = [[], {"items": "x"}, {}, {"items": [1] * 501}, {"items": [], "extra": 1}]
    for body in bodies:
        response = await client.post(INGEST, headers=ingest_key, json=body)
        assert response.status_code == 422, body
    response = await client.post(INGEST, headers=ingest_key, content=b"{not json")
    assert response.status_code == 422
    huge = await client.post(INGEST, headers=ingest_key, content=b" " * (1024 * 1024 + 1))
    assert huge.status_code == 413
    assert await ingest(client, ingest_key, []) == {"accepted": 0, "rejected": []}


async def test_full_batch_of_500(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    trace = trace_id()
    items = [_execution(trace)] + [span(trace, f"{i:016x}", phase="point") for i in range(499)]
    assert await ingest(client, ingest_key, items) == {"accepted": 500, "rejected": []}
    listed = (await client.get(EXECUTIONS, headers=owner.headers)).json()["data"]
    assert listed[0]["span_count"] == 499


async def test_span_limit_is_too_large(
    client: AsyncClient, ingest_key: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_module, "MAX_SPANS_PER_EXECUTION", 2)
    trace, first = trace_id(), span_id()
    result = await ingest(
        client,
        ingest_key,
        [_execution(trace), span(trace, first, "start"), span(trace, span_id())],
    )
    assert result == {"accepted": 3, "rejected": []}
    result = await ingest(
        client, ingest_key, [span(trace, span_id()), span(trace, first, "end", status="ok")]
    )
    assert [(r["index"], r["code"]) for r in result["rejected"]] == [(0, "too_large")]
    assert result["accepted"] == 1


async def test_merge_end_before_start(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, sid = created["trace_id"], span_id()
    end = span(trace, sid, "end", status="ok", output={"o": 1}, attributes={"shared": "end"})
    await ingest(client, ingest_key, [end])
    half = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert (half["started_at"], half["ended_at"], half["duration_ms"]) == (T1, T1, 0)
    assert half["attributes"] == {"shared": "end", "agentops.start_missing": True}
    assert (half["status"], half["output"], half["input"]) == ("ok", {"o": 1}, None)

    begin = span(trace, sid, "start", input="in", attributes={"shared": "start", "extra": 1})
    await ingest(client, ingest_key, [begin])
    merged = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert (merged["started_at"], merged["ended_at"], merged["duration_ms"]) == (T0, T1, 1500)
    assert merged["attributes"] == {"shared": "end", "extra": 1}
    assert (merged["status"], merged["output"], merged["input"]) == ("ok", {"o": 1}, "in")


async def test_merge_first_values_win(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, sid, parent = created["trace_id"], span_id(), span_id()
    first = span(
        trace,
        sid,
        "start",
        name="first",
        kind="tool_call",
        attempt=2,
        input="one",
        parent_span_id=parent,
        status="error",
        output="ignored on start",
        attributes={"a": 1, "agentops.start_missing": True, "agentops.redactions": {"x": 9}},
    )
    second = span(
        trace,
        sid,
        "start",
        start_time="2026-12-03T10:14:59Z",
        name="second",
        kind="custom",
        attempt=3,
        input="two",
        parent_span_id=span_id(),
        attributes={"a": 2, "b": 2},
    )
    end_one = span(trace, sid, "end", status="error", output="out1", error={"type": "E1"})
    end_two = span(
        trace,
        sid,
        "end",
        end_time=T2,
        status="ok",
        output="out2",
        error={"type": "E2", "message": "m"},
    )
    for item in (first, second, end_one, end_two):
        assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    merged = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert (merged["name"], merged["kind"], merged["attempt"]) == ("first", "tool_call", 2)
    assert (merged["input"], merged["parent_span_id"]) == ("one", parent)
    assert merged["started_at"] == "2026-12-03T10:14:59Z"
    assert merged["attributes"] == {"a": 1, "b": 2}
    assert (merged["ended_at"], merged["status"], merged["output"]) == (T1, "error", "out1")
    assert (merged["error_type"], merged["error_message"]) == ("E1", "m")
    assert merged["duration_ms"] == 2500


async def test_point_span(client: AsyncClient, owner: Member, ingest_key: dict[str, str]) -> None:
    created = await start(client, ingest_key)
    sid = span_id()
    await ingest(client, ingest_key, [span(created["trace_id"], sid, "point", end_time=T2)])
    point = (await spans_by_id(client, owner.headers, created["id"]))[sid]
    assert (point["started_at"], point["ended_at"], point["duration_ms"]) == (T0, T0, 0)


async def test_late_spans_after_terminal(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], clock: FakeClock
) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    await ingest(client, ingest_key, [_completion(trace, "FAILED", error={"type": "boom"})])
    clock.advance(60)
    late = await ingest(client, ingest_key, [span(trace, span_id(), kind="llm_call")])
    assert late == {"accepted": 1, "rejected": []}
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["status"], detail["error_type"], detail["span_count"]) == ("FAILED", "boom", 1)
    assert detail["last_event_at"] == clock.now.isoformat().replace("+00:00", "Z")
    assert detail["cost_complete"] is False


async def test_totals_and_cost(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, open_llm = created["trace_id"], span_id()
    llm: dict[str, Any] = {
        "kind": "llm_call",
        "attributes": {"gen_ai.system": " Anthropic ", "gen_ai.request.model": "claude-x"},
    }
    items = [
        span(
            trace, span_id(), usage={"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.5}, **llm
        ),
        span(
            trace, span_id(), usage={"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.25}, **llm
        ),
        span(trace, span_id(), kind="tool_call", usage={"input_tokens": 1000, "cost_usd": 9}),
        span(trace, open_llm, "start", **llm),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 4
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["input_tokens"], detail["output_tokens"], detail["total_tokens"]) == (11, 7, 18)
    assert (detail["cost_usd"], detail["cost_complete"], detail["span_count"]) == (
        "0.750000",
        False,
        4,
    )
    await ingest(
        client,
        ingest_key,
        [span(trace, open_llm, "end", kind="llm_call", usage={"input_tokens": 4})],
    )
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["input_tokens"], detail["cost_usd"], detail["cost_complete"]) == (
        15,
        "0.750000",
        False,
    )
    spans = await spans_by_id(client, owner.headers, created["id"])
    assert spans[open_llm]["cost_source"] == "unknown_model"
    assert {s["cost_source"] for s in spans.values()} == {"client_reported", "unknown_model", None}
    assert {(s["provider"], s["model"]) for s in spans.values() if s["kind"] == "llm_call"} == {
        ("anthropic", "claude-x")
    }
    await ingest(
        client, ingest_key, [span(trace, open_llm, "end", kind="llm_call", usage={"cost_usd": 1})]
    )
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["cost_usd"], detail["cost_complete"]) == ("1.750000", True)
    spans = await spans_by_id(client, owner.headers, created["id"])
    assert spans[open_llm]["cost_source"] == "client_reported"

    only_open = await start(client, ingest_key)
    await ingest(client, ingest_key, [span(only_open["trace_id"], span_id(), "start", **llm)])
    detail = (await get(client, owner.headers, only_open["id"])).json()["data"]
    assert (detail["cost_usd"], detail["cost_complete"]) == (None, False)


@pytest.mark.parametrize("origin", ["runtime", "demo"])
async def test_server_origins_refuse_events(
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
    origin: str,
) -> None:
    created = await start(client, ingest_key)
    trace = trace_id()
    await admin.execute(
        text(
            "INSERT INTO executions (id, tenant_id, agent_id, workflow_id, trace_id, origin,"
            " status, created_at) VALUES (:id, :t, :a, :w, :trace, :o, 'RUNNING', now())"
        ),
        {
            "id": (execution_id := uuid7()),
            "t": owner.tenant_id,
            "a": created["agent_id"],
            "w": (
                await insert_workflow(admin, owner.tenant_id, created["agent_id"])
                if origin == "runtime"
                else None
            ),
            "trace": trace,
            "o": origin,
        },
    )
    await admin.commit()
    result = await ingest(client, ingest_key, [span(trace, span_id()), _completion(trace)])
    assert [r["code"] for r in result["rejected"]] == ["validation", "validation"]
    path = f"{EXECUTIONS}/{execution_id}"
    events = await client.post(
        f"{path}/events", headers=ingest_key, json={"items": [span(None, span_id())]}
    )
    assert events.json()["rejected"][0]["code"] == "validation"
    complete = await client.post(
        f"{path}/complete", headers=ingest_key, json={"status": "COMPLETED"}
    )
    assert complete.status_code == 422
    detail = (await client.get(path, headers=owner.headers)).json()["data"]
    assert (detail["origin"], detail["status"], detail["span_count"]) == (origin, "RUNNING", 0)


async def test_execution_events_endpoint(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    other = await start(client, ingest_key)
    path = f"{EXECUTIONS}/{created['id']}/events"
    items = [
        span(None, span_id()),
        span(created["trace_id"], span_id(), type="span"),
        span(other["trace_id"], span_id()),
        {"type": "completion", "status": "COMPLETED"},
        "text",
    ]
    response = await client.post(path, headers=ingest_key, json={"items": items})
    assert response.status_code == 200
    assert response.json()["accepted"] == 2
    assert [(r["index"], r["code"]) for r in response.json()["rejected"]] == [
        (2, "validation"),
        (3, "validation"),
        (4, "validation"),
    ]
    assert len(await spans_by_id(client, owner.headers, created["id"])) == 2
    assert await spans_by_id(client, owner.headers, other["id"]) == {}
    too_many = await client.post(path, headers=ingest_key, json={"items": [{}] * 501})
    assert too_many.status_code == 422


async def test_trace_tree(client: AsyncClient, owner: Member, ingest_key: dict[str, str]) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    ids = {name: f"{i:016x}" for i, name in enumerate("abcdefgh", start=1)}

    def at(second: int, name: str, parent: str | None, **fields: Any) -> dict[str, Any]:
        time = f"2026-12-03T10:15:0{second}Z"
        parent_id = ids.get(parent or "", parent)
        return span(
            trace, ids[name], start_time=time, end_time=time, parent_span_id=parent_id, **fields
        )

    items = [
        at(1, "a", None, kind="agent_decision"),
        at(
            2,
            "b",
            "a",
            kind="llm_call",
            usage={"input_tokens": 3, "output_tokens": 4, "cost_usd": 0.1},
        ),
        at(3, "c", "b", kind="tool_call"),
        at(4, "d", "ffffffffffffffff"),
        at(5, "e", "f"),
        at(6, "f", "e"),
        at(7, "g", "g"),
        at(8, "h", "a", kind="llm_call", usage={"input_tokens": 1, "output_tokens": 1}),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 8
    response = await get(client, owner.headers, f"{created['id']}/trace")
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["execution_id"], data["trace_id"], data["status"]) == (
        created["id"],
        trace,
        "RUNNING",
    )

    def shape(nodes: list[dict[str, Any]]) -> list[Any]:
        names = {v: k for k, v in ids.items()}
        return [(names[n["span_id"]], shape(n["children"])) for n in nodes]

    assert shape(data["spans"]) == [
        ("a", [("b", [("c", [])]), ("h", [])]),
        ("d", []),
        ("g", []),
        ("e", [("f", [])]),
    ]
    assert data["totals"] == {
        "agent_decision": {"count": 1, "input_tokens": 0, "output_tokens": 0, "cost_usd": "0"},
        "llm_call": {"count": 2, "input_tokens": 4, "output_tokens": 5, "cost_usd": "0.100000"},
        "tool_call": {"count": 1, "input_tokens": 0, "output_tokens": 0, "cost_usd": "0"},
        "custom": {"count": 4, "input_tokens": 0, "output_tokens": 0, "cost_usd": "0"},
    }
    events = (await get(client, owner.headers, f"{created['id']}/events")).json()["data"]
    assert [e["span_id"] for e in events] == list(ids.values())
    assert "children" not in events[0]
    empty = await start(client, ingest_key)
    trace_data = (await get(client, owner.headers, f"{empty['id']}/trace")).json()["data"]
    assert (trace_data["spans"], trace_data["totals"]) == ([], {})


async def test_deep_parent_chain_is_capped(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    items = [
        span(trace, f"{i:016x}", "point", parent_span_id=f"{i - 1:016x}" if i else None)
        for i in range(100)
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 100
    response = await get(client, owner.headers, f"{created['id']}/trace")
    assert response.status_code == 200
    depth, parent, node = 0, None, response.json()["data"]["spans"][0]
    while node["children"]:
        depth, parent, node = depth + 1, node, node["children"][0]
    assert depth == 64
    assert parent is not None
    assert [int(child["span_id"], 16) for child in parent["children"]] == list(range(64, 100))


async def test_concurrent_batches_do_not_deadlock(app: FastAPI, ingest_key: dict[str, str]) -> None:
    """Batches that touch the same traces or new agent names in opposite orders."""
    clients = [new_client(app), new_client(app)]

    def traces(first: str, second: str) -> list[Any]:
        spans = [span(first, span_id()) for _ in range(20)]
        return [_execution(first), *spans, _execution(second), span(second, span_id())]

    try:
        for round_ in range(3):
            one, two = trace_id(), trace_id()
            names = [f"x{round_}", f"y{round_}"]
            pairs = [
                (traces(one, two), traces(two, one)),
                (
                    [_execution(trace_id(), agent_name=name) for name in names],
                    [_execution(trace_id(), agent_name=name) for name in reversed(names)],
                ),
            ]
            for left, right in pairs:
                responses = await asyncio.gather(
                    clients[0].post(INGEST, headers=ingest_key, json={"items": left}),
                    clients[1].post(INGEST, headers=ingest_key, json={"items": right}),
                )
                for response in responses:
                    assert response.status_code == 200, response.text
                    assert response.json()["rejected"] == []
    finally:
        for c in clients:
            await c.aclose()


async def test_concurrent_full_batches_stay_within_the_lock_table(
    app: FastAPI, ingest_key: dict[str, str]
) -> None:
    """Postgres shares one lock table across the cluster, so a batch must hold few locks."""

    def batch() -> list[Any]:
        return [_execution(trace_id(), agent_name=f"agent-{i % 70}") for i in range(500)]

    clients = [
        AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://testserver",
        )
        for _ in range(14)
    ]
    try:
        # Registered first: new agents serialise batches on the tenant's agent creation lock.
        await ingest(clients[0], ingest_key, batch()[:70])
        responses = await asyncio.gather(
            *(c.post(INGEST, headers=ingest_key, json={"items": batch()}) for c in clients)
        )
    finally:
        for c in clients:
            await c.aclose()
    assert [r.status_code for r in responses] == [200] * 14
    assert [r.json()["rejected"] for r in responses] == [[]] * 14


async def test_events_are_paged_and_the_trace_has_no_payloads(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    sids = [span_id() for _ in range(5)]
    items = [span(created["trace_id"], sid, input={"i": i}) for i, sid in enumerate(sids)]
    assert (await ingest(client, ingest_key, items))["accepted"] == 5
    path = f"{EXECUTIONS}/{created['id']}/events"
    seen, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        response = await client.get(path, headers=owner.headers, params=params)
        assert response.status_code == 200, response.text
        assert len(response.json()["data"]) <= 2
        seen += [(event["span_id"], event["input"]) for event in response.json()["data"]]
        cursor = response.json()["meta"]["next_cursor"]
        if cursor is None:
            break
    assert seen == [(sid, {"i": i}) for i, sid in enumerate(sids)]
    for params in ({"cursor": "nope"}, {"limit": 0}, {"limit": 21}):
        response = await client.get(path, headers=owner.headers, params=params)
        assert response.status_code == 422, params
    tree = (await get(client, owner.headers, f"{created['id']}/trace")).json()["data"]["spans"]
    assert len(tree) == 5
    for node in tree:
        assert not {"input", "output", "error_message", "stack_trace", "attributes"} & set(node)


async def test_merged_attributes_stay_under_the_field_cap(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    sid = span_id()
    for i in range(3):
        item = span(created["trace_id"], sid, "start", attributes={f"k{i}": "x" * 150_000})
        assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    size = await admin.scalar(text("SELECT octet_length(attributes::text) FROM spans"))
    await admin.rollback()
    assert size <= MAX_FIELD_BYTES
    attributes = (await spans_by_id(client, owner.headers, created["id"]))[sid]["attributes"]
    assert set(attributes) == {"k0", MARKER}


async def test_jsonb_fields_are_capped_as_postgres_prints_them(
    client: AsyncClient, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    # jsonb prints numbers in fixed point, so 1e-300 takes 302 bytes there.
    tiny = {f"f{i:05d}": 1e-300 for i in range(13000)}
    spaced = {f"k{i:05d}": 0 for i in range(22000)}
    for metadata in (tiny, spaced):
        await start(client, ingest_key, metadata=metadata)
    created = await start(client, ingest_key)
    item = span(created["trace_id"], span_id(), attributes=tiny)
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    sizes = await admin.execute(
        text(
            "SELECT octet_length(metadata::text) FROM executions"
            " UNION ALL SELECT octet_length(attributes::text) FROM spans"
        )
    )
    assert max(sizes.scalars()) <= MAX_FIELD_BYTES
    await admin.rollback()


async def test_server_markers_survive_the_cap(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    sid = span_id()
    # Fits the compact cap but not jsonb spacing, so only the jsonb cap cuts it.
    attributes = {f"k{i:05d}": 0 for i in range(22000)} | {"s": "x " + SECRET}
    item = span(created["trace_id"], sid, "end", attributes=attributes)
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    stored = (await spans_by_id(client, owner.headers, created["id"]))[sid]["attributes"]
    assert stored[MARKER] is True
    assert stored["agentops.start_missing"] is True
    assert stored["agentops.redactions"]


async def test_kind_cannot_switch_to_or_from_llm_call(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, llm, tool = created["trace_id"], span_id(), span_id()
    openai = {"gen_ai.system": "openai"}
    items = [
        span(trace, llm, "start", kind="llm_call"),
        span(trace, llm, "end", kind="tool_call", usage={"cost_usd": 0.5}),
        span(trace, tool, "start", kind="tool_call"),
        span(trace, tool, "end", kind="llm_call", usage={"cost_usd": 0.25}, attributes=openai),
    ]
    result = await ingest(client, ingest_key, items)
    assert [(r["index"], r["code"]) for r in result["rejected"]] == [
        (1, "validation"),
        (3, "validation"),
    ]
    stored = await spans_by_id(client, owner.headers, created["id"])
    assert (stored[llm]["kind"], stored[llm]["cost_usd"]) == ("llm_call", None)
    assert (stored[tool]["provider"], stored[tool]["cost_source"]) == (None, None)


async def test_start_missing_and_attempt_merge(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, known, retried = created["trace_id"], span_id(), span_id()
    items = [
        span(trace, known, "end", start_time=T0),
        span(trace, retried, "start"),
        span(trace, retried, "end", attempt=3),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 3
    stored = await spans_by_id(client, owner.headers, created["id"])
    assert (stored[known]["started_at"], stored[known]["attributes"]) == (T0, {})
    assert stored[retried]["attempt"] == 3


async def test_attributes_are_capped_in_the_unit_the_merge_measures(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    trace, near = created["trace_id"], span_id()
    # Compact JSON fits the cap, jsonb text with a space after each colon and comma does not.
    spaced = {f"k{i:05d}": "x" * 119 for i in range(2000)}
    redacted = {f"k{i}": "x" * 900 + " " + SECRET for i in range(300)}
    items = [
        span(trace, near, "start", attributes=spaced),
        span(trace, span_id(), attributes=redacted),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 2
    sizes = (
        await admin.execute(text("SELECT octet_length(attributes::text) FROM spans"))
    ).scalars()
    assert max(sizes) <= MAX_FIELD_BYTES
    await admin.rollback()
    before = (await spans_by_id(client, owner.headers, created["id"]))[near]["attributes"]
    assert (await ingest(client, ingest_key, [span(trace, near, "end")]))["accepted"] == 1
    after = (await spans_by_id(client, owner.headers, created["id"]))[near]["attributes"]
    assert after == before


async def test_new_agents_in_crossing_batches_do_not_deadlock(
    app: FastAPI, ingest_key: dict[str, str]
) -> None:
    """Each batch registers a new agent before or after the spans of one shared trace."""
    clients = [
        AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://testserver",
        )
        for _ in range(8)
    ]
    try:
        shared = (await start(clients[0], ingest_key))["trace_id"]

        def batch(k: int) -> list[Any]:
            new = _execution(trace_id(), agent_name=f"new-{k}")
            filler = [span(shared, span_id(), input="x" * 1500) for _ in range(40)]
            return [*filler, new] if k % 2 else [new, *filler]

        responses = await asyncio.gather(
            *(
                c.post(INGEST, headers=ingest_key, json={"items": batch(k)})
                for k, c in enumerate(clients)
            )
        )
    finally:
        for c in clients:
            await c.aclose()
    assert [r.status_code for r in responses] == [200] * 8


async def test_a_long_lock_wait_is_a_retryable_503(
    client: AsyncClient,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "LOCK_TIMEOUT", "200ms", raising=False)
    created = await start(client, ingest_key)
    await admin.execute(
        text("SELECT 1 FROM executions WHERE id = :id FOR UPDATE"), {"id": created["id"]}
    )
    try:
        responses = [
            await client.post(
                INGEST, headers=ingest_key, json={"items": [span(created["trace_id"], span_id())]}
            ),
            await client.post(
                f"{EXECUTIONS}/{created['id']}/events",
                headers=ingest_key,
                json={"items": [span(None, span_id())]},
            ),
            await client.post(
                f"{EXECUTIONS}/{created['id']}/complete",
                headers=ingest_key,
                json={"status": "COMPLETED"},
            ),
        ]
    finally:
        await admin.rollback()
    for response in responses:
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"] == "1"


async def test_zero_cost_with_a_huge_exponent_is_zero(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    usage = {"cost_usd": "0E-16384"}
    item = span(created["trace_id"], span_id(), kind="llm_call", usage=usage)
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["cost_usd"], detail["cost_complete"]) == ("0.000000", True)
