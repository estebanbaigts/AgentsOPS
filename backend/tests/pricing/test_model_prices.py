"""Migration 0006, the seed, grants on model_prices and GET /model-prices."""

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from tests.agents.conftest import api_key
from tests.conftest import BACKEND_DIR
from tests.executions.conftest import ingest, ingest_key, span, span_id, start  # noqa: F401
from tests.pricing.conftest import MODEL_PRICES, TEST_PROVIDER, seed_rows
from tests.tenants.conftest import AddMember, Member, add_member, owner  # noqa: F401

APP_FORBIDDEN = [
    "INSERT INTO model_prices (id, provider, model, input_usd_per_mtok, output_usd_per_mtok,"
    " effective_from, source_note) VALUES (gen_random_uuid(), 'x', 'y', 1, 1, now(), 'z')",
    "UPDATE model_prices SET input_usd_per_mtok = 0",
    "DELETE FROM model_prices",
    "TRUNCATE model_prices",
]
CHECKS = [
    ("provider", "Not-Lower"),
    ("provider", ""),
    ("model", ""),
    ("model", "m" * 129),
    ("input_usd_per_mtok", "-1"),
    ("output_usd_per_mtok", "-0.000001"),
    ("source_note", ""),
    ("source_note", "n" * 501),
]


def _key(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["provider"],
        row["model"],
        Decimal(row["input_usd_per_mtok"]),
        Decimal(row["output_usd_per_mtok"]),
        str(row["effective_from"]),
        row["source_note"],
    )


async def _stored(admin: AsyncConnection) -> list[dict[str, Any]]:
    rows = (await admin.execute(text("SELECT * FROM model_prices"))).mappings().all()
    await admin.rollback()
    return [dict(row) for row in rows]


async def test_seed_matches_the_file(admin: AsyncConnection) -> None:
    stored = await _stored(admin)
    assert sorted(map(_key, stored)) == sorted(map(_key, seed_rows()))
    assert len(stored) == len(seed_rows()) == 29
    assert {row["model"] for row in stored if row["provider"] == "mock"} == {
        "mock-small",
        "mock-large",
    }


@pytest.mark.parametrize("sql", APP_FORBIDDEN)
async def test_app_role_cannot_write_model_prices(database: Database, sql: str) -> None:
    async with database.tenant_session(uuid7()) as session:
        assert await session.scalar(text("SELECT count(*) FROM model_prices")) == len(seed_rows())
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text(sql))


async def test_auth_role_cannot_read_model_prices(database: Database) -> None:
    async with database.auth_session() as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT id FROM model_prices"))


@pytest.mark.parametrize(("column", "value"), CHECKS)
async def test_checks(admin: AsyncConnection, column: str, value: str) -> None:
    row = {
        "provider": "p",
        "model": "m",
        "input_usd_per_mtok": "1",
        "output_usd_per_mtok": "1",
        "source_note": "s",
        column: value,
    }
    with pytest.raises(DBAPIError, match="violates check constraint"):
        await admin.execute(
            text(
                "INSERT INTO model_prices (id, provider, model, input_usd_per_mtok,"
                " output_usd_per_mtok, effective_from, source_note) VALUES (gen_random_uuid(),"
                " :provider, :model, CAST(:input_usd_per_mtok AS numeric),"
                " CAST(:output_usd_per_mtok AS numeric), current_date, :source_note)"
            ),
            row,
        )
    await admin.rollback()


async def test_migration_0006_downgrades_and_upgrades(
    *,
    migrator_url: str,
    migrator_engine: AsyncEngine,
    database: Database,
    admin: AsyncConnection,
    client: AsyncClient,
    ingest_key: dict[str, str],  # noqa: F811
) -> None:
    trace = (await start(client, ingest_key))["trace_id"]
    attributes = {"gen_ai.system": "mock", "gen_ai.request.model": "mock-small"}
    priced = span(
        trace, span_id(), kind="llm_call", attributes=attributes, usage={"input_tokens": 10}
    )
    await ingest(
        client,
        ingest_key,
        [priced | {"start_time": "2026-12-08T12:00:00Z", "end_time": "2026-12-08T12:00:01Z"}],
    )
    assert await admin.scalar(text("SELECT count(*) FROM spans WHERE price_id IS NOT NULL")) == 1
    await admin.rollback()
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.attributes["url"] = migrator_url
    fkey = "SELECT count(*) FROM pg_constraint WHERE conname = 'spans_price_fkey'"
    table = "SELECT to_regclass('public.model_prices') IS NOT NULL"
    try:
        await asyncio.to_thread(command.downgrade, config, "0005")
        async with migrator_engine.connect() as connection:
            assert await connection.scalar(text(table)) is False
            assert await connection.scalar(text(fkey)) == 0
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
        # Pooled connections may hold prepared statements on the dropped table.
        await migrator_engine.dispose()
        await database.app_engine.dispose()
        await database.auth_engine.dispose()
    async with migrator_engine.connect() as connection:
        assert await connection.scalar(text(fkey)) == 1
        assert (
            await connection.scalar(text("SELECT count(*) FROM spans WHERE price_id IS NOT NULL"))
            == 0
        )
    assert len(await _stored(admin)) == len(seed_rows())


async def _all(client: AsyncClient, headers: dict[str, str], limit: int, **params: Any) -> Any:
    items, cursor = [], None
    while True:
        query = {"limit": limit, **params} | ({"cursor": cursor} if cursor else {})
        response = await client.get(MODEL_PRICES, headers=headers, params=query)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["meta"]["limit"] == limit
        assert len(body["data"]) <= limit
        items.extend(body["data"])
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            return items


async def test_list_is_sorted_and_paged(
    client: AsyncClient,
    owner: Member,  # noqa: F811
    dated_prices: dict[str, str],
) -> None:
    everything = await _all(client, owner.headers, 200)
    assert len(everything) == len(seed_rows()) + 2
    order = [(i["provider"], i["model"], i["effective_from"]) for i in everything]
    assert order == sorted(sorted(order, key=lambda o: o[2], reverse=True), key=lambda o: o[:2])
    for size in (1, 5, 27):
        assert await _all(client, owner.headers, size) == everything
    dated = await _all(client, owner.headers, 1, provider=TEST_PROVIDER)
    assert [item["id"] for item in dated] == [dated_prices["late"], dated_prices["early"]]
    assert dated[0] == {
        "id": dated_prices["late"],
        "provider": TEST_PROVIDER,
        "model": "m1",
        "input_usd_per_mtok": "3.000000",
        "output_usd_per_mtok": "4.000000",
        "effective_from": "2026-06-01",
        "source_note": "test price",
    }


async def test_filters(client: AsyncClient, owner: Member) -> None:  # noqa: F811
    openai = await _all(client, owner.headers, 50, provider=" OpenAI ")
    assert len(openai) == 12
    assert {item["provider"] for item in openai} == {"openai"}
    exact = await _all(client, owner.headers, 50, provider="openai", model="gpt-5.4")
    assert [(item["model"], item["input_usd_per_mtok"]) for item in exact] == [
        ("gpt-5.4", "2.500000")
    ]
    assert exact[0]["source_note"].endswith(", list price as of 2026-12-08")
    assert await _all(client, owner.headers, 50, model="gpt-5") == []
    assert len(await _all(client, owner.headers, 50, model="mock-small")) == 1


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"cursor": "not base64!"},
        {"cursor": "WzFd"},
        {"cursor": "WzEsIDIsIDNd"},
        {"cursor": "WyJhIiwgImIiLCAibm90IGEgZGF0ZSJd"},
        {"cursor": "WyJhXHUwMDAwIiwgImIiLCAiMjAyNi0wMS0wMSJd"},
        {"cursor": "WyJcdWQ4MDAiLCJiIiwiMjAyNi0wMS0wMSJd"},
        {"cursor": "x" * 2049},
        {"provider": "Bad Provider"},
        {"model": "m" * 129},
    ],
)
async def test_invalid_queries_are_422(
    client: AsyncClient,
    owner: Member,  # noqa: F811
    params: dict[str, Any],
) -> None:
    response = await client.get(MODEL_PRICES, headers=owner.headers, params=params)
    assert response.status_code == 422, response.text


async def test_permissions(
    client: AsyncClient,
    owner: Member,  # noqa: F811
    add_member: AddMember,  # noqa: F811
) -> None:
    viewer = await add_member("viewer")
    read_key = await api_key(client, owner, ["read"])
    ingest_only = await api_key(client, owner, ["ingest"])
    for headers in (viewer.headers, read_key):
        response = await client.get(MODEL_PRICES, headers=headers)
        assert response.status_code == 200, response.text
    assert (await client.get(MODEL_PRICES, headers=ingest_only)).status_code == 403
    assert (await client.get(MODEL_PRICES)).status_code == 401
