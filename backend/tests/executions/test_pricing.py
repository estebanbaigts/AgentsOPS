"""Server side cost from model_prices at ingestion: lookup, precedence, merge and totals."""

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.executions.conftest import EXECUTIONS, get, ingest, span, span_id, spans_by_id, start
from tests.pricing.conftest import TEST_PROVIDER, dated_prices  # noqa: F401
from tests.tenants.conftest import Member

DAY = {"start_time": "2026-12-08T12:00:00Z", "end_time": "2026-12-08T12:00:02Z"}


def _llm(provider: str, model: str, **usage: Any) -> dict[str, Any]:
    attributes = {"gen_ai.system": provider, "gen_ai.request.model": model}
    fields: dict[str, Any] = {"kind": "llm_call", "attributes": attributes, **DAY}
    return fields | ({"usage": usage} if usage else {})


async def _price_ids(admin: AsyncConnection) -> dict[str, str | None]:
    rows = (await admin.execute(text("SELECT span_id, price_id::text FROM spans"))).all()
    await admin.rollback()
    return {row.span_id: row.price_id for row in rows}


async def _seed_id(admin: AsyncConnection, provider: str, model: str) -> str:
    found = await admin.scalar(
        text("SELECT id::text FROM model_prices WHERE provider = :p AND model = :m"),
        {"p": provider, "m": model},
    )
    await admin.rollback()
    assert isinstance(found, str)
    return found


async def _costs(client: AsyncClient, owner: Member, execution_id: str) -> dict[str, Any]:
    stored = await spans_by_id(client, owner.headers, execution_id)
    return {sid: (item["cost_usd"], item["cost_source"]) for sid, item in stored.items()}


async def test_lookup_and_precedence(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    cases: list[tuple[dict[str, Any], tuple[str | None, str]]] = [
        (
            _llm("anthropic", "claude-sonnet-4-6", input_tokens=1000, output_tokens=2000),
            ("0.033000", "computed"),
        ),
        (
            _llm(
                " Anthropic ",
                "claude-sonnet-4-6",
                input_tokens=1000,
                output_tokens=2000,
                cost_usd=99,
            ),
            ("0.033000", "computed"),
        ),
        (
            _llm("anthropic", "claude-sonnet-4-6-20261101", input_tokens=1000),
            ("0.003000", "computed"),
        ),
        (_llm("openai", "gpt-5.4-2026-03-05", output_tokens=1000), ("0.015000", "computed")),
        (_llm("openai", "gpt-5.4@latest", input_tokens=1000), ("0.002500", "computed")),
        (_llm("openai", "gpt-5.4-mini", input_tokens=1000), (None, "unknown_model")),
        (
            _llm("openai", "gpt-5.4-mini", input_tokens=1000, cost_usd=0.5),
            ("0.500000", "client_reported"),
        ),
        (_llm("anthropic", "gpt-5.4", input_tokens=1000), (None, "unknown_model")),
        (_llm("mock", "mock-large", input_tokens=1_000_000), ("3.000000", "computed")),
        (_llm("anthropic", "claude-haiku-5-5", input_tokens=15), ("0.000002", "computed")),
        (_llm("anthropic", "claude-haiku-5-5", input_tokens=5), ("0.000000", "computed")),
        (_llm("anthropic", "claude-sonnet-4-6", cost_usd=0.25), ("0.250000", "client_reported")),
        (_llm("anthropic", "claude-sonnet-4-6"), (None, "unknown_model")),
        (
            _llm("anthropic", "claude-sonnet-4-6", input_tokens=1000)
            | {"start_time": "2026-11-02T23:59:00Z", "end_time": "2026-11-02T23:59:59Z"},
            (None, "unknown_model"),
        ),
    ]
    sids = [span_id() for _ in cases]
    items = [span(trace, sid, **fields) for sid, (fields, _) in zip(sids, cases, strict=True)]
    assert (await ingest(client, ingest_key, items))["accepted"] == len(items)
    costs = await _costs(client, owner, created["id"])
    assert [costs[sid] for sid in sids] == [expected for _, expected in cases]
    price_ids = await _price_ids(admin)
    sonnet = await _seed_id(admin, "anthropic", "claude-sonnet-4-6")
    assert [price_ids[sid] for sid in sids[:3]] == [sonnet] * 3
    assert price_ids[sids[5]] is None
    assert price_ids[sids[6]] is None


async def test_point_and_end_events_are_priced_on_their_own_date(
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    admin: AsyncConnection,
    dated_prices: dict[str, str],  # noqa: F811
) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    attrs = {"gen_ai.system": TEST_PROVIDER, "gen_ai.response.model": "m1"}
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    dated = {
        "before": (
            "complete",
            {"start_time": "2025-12-31T10:00:00Z", "end_time": "2025-12-31T10:00:01Z"},
        ),
        "first_day": ("point", {"start_time": "2026-01-01T00:00:00Z"}),
        "between": ("end", {"end_time": "2026-03-01T10:00:00Z"}),
        "crossing": (
            "complete",
            {"start_time": "2026-05-31T23:59:00Z", "end_time": "2026-06-01T00:00:30Z"},
        ),
        "after": (
            "complete",
            {"start_time": "2026-07-01T10:00:00Z", "end_time": "2026-07-01T10:00:01Z"},
        ),
        "dated_model": ("point", {"start_time": "2026-07-01T10:00:00Z"}),
    }
    sids = {name: span_id() for name in dated}
    items = [
        span(
            trace,
            sids[name],
            phase,
            kind="llm_call",
            usage=usage,
            attributes=attrs
            | ({"gen_ai.response.model": "m1-20260701"} if name == "dated_model" else {}),
        )
        | times
        for name, (phase, times) in dated.items()
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == len(items)
    costs = await _costs(client, owner, created["id"])
    assert {name: costs[sid] for name, sid in sids.items()} == {
        "before": (None, "unknown_model"),
        "first_day": ("3.000000", "computed"),
        "between": ("3.000000", "computed"),
        "crossing": ("7.000000", "computed"),
        "after": ("7.000000", "computed"),
        "dated_model": ("7.000000", "computed"),
    }
    price_ids = await _price_ids(admin)
    assert price_ids[sids["between"]] == dated_prices["early"]
    assert price_ids[sids["after"]] == dated_prices["late"]
    # A price that spans reference cannot be deleted.
    with pytest.raises(IntegrityError):
        await admin.execute(
            text("DELETE FROM model_prices WHERE id = :id"), {"id": dated_prices["late"]}
        )
    await admin.rollback()


async def test_merge_keeps_the_first_cost_and_its_price(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    trace, sid, late = created["trace_id"], span_id(), span_id()
    priced = _llm("anthropic", "claude-opus-5", input_tokens=1000)
    items = [
        span(trace, sid, "start", **priced),
        span(trace, sid, "end", **_llm("anthropic", "claude-opus-5")),
        span(trace, sid, "end", **priced),
        span(trace, sid, "end", **_llm("openai", "gpt-5.5", input_tokens=10**6, cost_usd=1)),
        span(trace, late, "end", **_llm("anthropic", "claude-opus-5", cost_usd=2)),
        span(trace, late, "end", **priced),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == len(items)
    costs = await _costs(client, owner, created["id"])
    assert costs == {sid: ("0.005000", "computed"), late: ("2.000000", "client_reported")}
    price_ids = await _price_ids(admin)
    assert price_ids == {sid: await _seed_id(admin, "anthropic", "claude-opus-5"), late: None}


async def test_totals_count_computed_costs_as_known(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, open_llm = created["trace_id"], span_id()
    items = [
        span(trace, span_id(), **_llm("openai", "gpt-6-sol", input_tokens=100, output_tokens=10)),
        span(trace, span_id(), **_llm("custom", "own-model", cost_usd=0.5)),
        span(trace, open_llm, "start", **_llm("openai", "gpt-6-sol")),
    ]
    await ingest(client, ingest_key, items)
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["cost_usd"], detail["cost_complete"]) == ("0.500300", False)
    end = _llm("openai", "gpt-6-sol", input_tokens=1000)
    await ingest(client, ingest_key, [span(trace, open_llm, "end", **end)])
    detail = (await get(client, owner.headers, created["id"])).json()["data"]
    assert (detail["cost_usd"], detail["cost_complete"]) == ("0.502300", True)
    assert (detail["input_tokens"], detail["output_tokens"]) == (1100, 10)


async def test_prices_load_once_per_batch(
    app: FastAPI, client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace = created["trace_id"]
    statements: list[str] = []

    def record(*args: Any) -> None:
        statements.append(args[2])

    models = [("anthropic", "claude-opus-5"), ("openai", "gpt-5.4-2026-03-05"), ("x", "y")]
    items = [span(trace, span_id(), **_llm(*models[i % 3], input_tokens=i)) for i in range(500)]
    engine = app.state.db.app_engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert (await ingest(client, ingest_key, items))["accepted"] == 500
        path = f"{EXECUTIONS}/{created['id']}/events"
        events = [span(None, span_id(), **_llm("mock", "mock-small", input_tokens=1))] * 2
        response = await client.post(path, headers=ingest_key, json={"items": events})
        assert response.json()["accepted"] == 2
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert sum("model_prices" in statement for statement in statements) == 2
    costs = await _costs(client, owner, created["id"])
    assert {source for _, source in costs.values()} == {"computed", "unknown_model"}


async def test_start_attributes_then_end_usage_is_priced(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    trace, sid = created["trace_id"], span_id()
    usage = {"input_tokens": 1000, "output_tokens": 1000}
    items = [
        span(trace, sid, "start", **_llm("anthropic", "claude-opus-5") | DAY),
        span(trace, sid, "end", kind="llm_call", usage=usage, end_time=DAY["end_time"]),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 2
    assert (await _costs(client, owner, created["id"]))[sid] == ("0.030000", "computed")
    assert (await _price_ids(admin))[sid] == await _seed_id(admin, "anthropic", "claude-opus-5")


async def test_stored_tokens_then_attributes_is_priced(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, first, second = created["trace_id"], span_id(), span_id()
    usage = {"input_tokens": 1000, "output_tokens": 1000}
    items = [
        span(trace, first, "end", kind="llm_call", usage=usage, end_time=DAY["end_time"]),
        span(trace, first, "end", **_llm("anthropic", "claude-opus-5")),
        span(trace, second, "end", kind="llm_call", usage=usage, end_time=DAY["end_time"]),
        span(trace, second, "end", **_llm("anthropic", "claude-opus-5", input_tokens=10)),
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 4
    costs = await _costs(client, owner, created["id"])
    assert costs[first] == costs[second] == ("0.030000", "computed")


async def test_the_price_follows_the_stored_model(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], admin: AsyncConnection
) -> None:
    created = await start(client, ingest_key)
    trace, sid = created["trace_id"], span_id()
    ended = {"gen_ai.system": "openai", "gen_ai.response.model": "gpt-6-luna"}
    items = [
        span(trace, sid, "start", **_llm("openai", "gpt-5.5")),
        span(trace, sid, "end", **DAY, kind="llm_call", attributes=ended)
        | {"usage": {"input_tokens": 1_000_000}},
    ]
    assert (await ingest(client, ingest_key, items))["accepted"] == 2
    assert (await _costs(client, owner, created["id"]))[sid] == ("5.000000", "computed")
    row = (
        await admin.execute(
            text(
                "SELECT s.model, p.model AS priced FROM spans s"
                " JOIN model_prices p ON p.id = s.price_id WHERE s.span_id = :sid"
            ),
            {"sid": sid},
        )
    ).one()
    await admin.rollback()
    assert row.model.startswith(row.priced)
    assert (row.model, row.priced) == ("gpt-5.5", "gpt-5.5")


async def test_the_documented_example_date_is_priced(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    created = await start(client, ingest_key)
    trace, sid = created["trace_id"], span_id()
    attributes = {"gen_ai.system": "anthropic", "gen_ai.request.model": "claude-opus-5"}
    item = span(trace, sid, kind="llm_call", attributes=attributes, usage={"input_tokens": 1000})
    assert (await ingest(client, ingest_key, [item]))["accepted"] == 1
    assert (await _costs(client, owner, created["id"]))[sid] == ("0.005000", "computed")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-4-6", "0.030000"),
        ("claude-mythos-5-2", "0.048000"),
        ("claude-mythos-5-1", "0.060000"),
    ],
)
async def test_listed_claude_models_are_seeded(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], model: str, expected: str
) -> None:
    created = await start(client, ingest_key)
    trace, sid = created["trace_id"], span_id()
    fields = _llm("anthropic", model, input_tokens=1000, output_tokens=1000)
    assert (await ingest(client, ingest_key, [span(trace, sid, **fields)]))["accepted"] == 1
    assert (await _costs(client, owner, created["id"]))[sid] == (expected, "computed")
