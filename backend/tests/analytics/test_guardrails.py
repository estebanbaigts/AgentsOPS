"""Statement timeout mapping, the per tenant concurrency limit, and who may read analytics."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.modules.analytics import service
from tests.analytics.conftest import ROUTES, call
from tests.conftest import DOWN_REDIS_URL, bearer, register_user
from tests.tenants.conftest import AddMember, Member

type Scope = Callable[..., Awaitable[Any]]


def _before_scope(
    monkeypatch: pytest.MonkeyPatch, hook: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    original: Scope = service._scope

    async def scope(session: AsyncSession, *args: Any) -> Any:
        await hook(session)
        return await original(session, *args)

    monkeypatch.setattr(service, "_scope", scope)


async def _tenant(client: AsyncClient, email: str, name: str) -> Member:
    registered = await register_user(client, email=email, tenant_name=name)
    return Member(
        user_id=registered["user_id"],
        email=email,
        tenant_id=registered["tenant_id"],
        headers=bearer(registered["access_token"]),
        refresh_token=registered["refresh_token"],
    )


async def _slots(redis: Redis, owner: Member) -> int:
    return int(await redis.get(f"ao:analytics:{owner.tenant_id}") or 0)


async def test_timeout_answers_503(
    client: AsyncClient, owner: Member, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(session: AsyncSession) -> None:
        await session.execute(text("SELECT pg_sleep(1)"))

    # The sleep only fails if the SET LOCAL took effect: the role default is 10 s.
    monkeypatch.setattr(service, "STATEMENT_TIMEOUT", "50ms")
    _before_scope(monkeypatch, slow)
    for route in ROUTES:
        response = await call(client, owner, route)
        assert response.status_code == 503, response.text
        assert response.json()["type"].endswith("/analytics_timeout")
        assert response.headers["Retry-After"] == "5"
    assert await _slots(redis, owner) == 0


async def test_other_database_errors_are_not_mapped(
    client: AsyncClient, owner: Member, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(session: AsyncSession) -> None:
        await session.execute(text("SELECT 1 / 0"))

    _before_scope(monkeypatch, broken)
    # The test transport raises what the app turns into a generic 500.
    with pytest.raises(DBAPIError):
        await call(client, owner, "overview")
    assert await _slots(redis, owner) == 0


async def test_fifth_request_in_flight_is_refused(
    client: AsyncClient, owner: Member, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def hold(session: AsyncSession) -> None:
        await release.wait()

    _before_scope(monkeypatch, hold)
    held = [asyncio.create_task(call(client, owner, "overview")) for _ in range(4)]
    for _ in range(500):
        if await _slots(redis, owner) == 4:
            break
        await asyncio.sleep(0.01)
    try:
        assert await _slots(redis, owner) == 4
        # A bounded wait: a fifth request let through would block on release forever.
        refused = await asyncio.wait_for(call(client, owner, "llm"), 5)
        assert refused.status_code == 429, refused.text
        assert refused.json()["type"].endswith("/analytics_busy")
        assert refused.headers["Retry-After"] == "1"
    finally:
        release.set()
        statuses = [response.status_code for response in await asyncio.gather(*held)]
    assert statuses == [200] * 4
    assert await _slots(redis, owner) == 0
    assert (await call(client, owner, "llm")).status_code == 200
    assert 0 < await redis.ttl(f"ao:analytics:{owner.tenant_id}") <= service.BUSY_TTL_SECONDS


async def test_process_cap_leaves_connections_for_other_tenants(
    client: AsyncClient, owner: Member, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def hold(session: AsyncSession) -> None:
        await release.wait()

    _before_scope(monkeypatch, hold)
    second, third = [
        await _tenant(client, f"{name}@example.com", name) for name in ("second", "third")
    ]
    held = [
        asyncio.create_task(call(client, member, "overview"))
        for member in (owner, second)
        for _ in range(4)
    ]
    try:
        for _ in range(500):
            if await _slots(redis, owner) + await _slots(redis, second) == 8:
                break
            await asyncio.sleep(0.01)
        refused = await asyncio.wait_for(call(client, third, "overview"), 5)
        assert refused.status_code == 429, refused.text
        assert refused.json()["type"].endswith("/analytics_busy")
        assert (await client.get("/api/v1/agents", headers=third.headers)).status_code == 200
    finally:
        release.set()
        statuses = [response.status_code for response in await asyncio.gather(*held)]
    assert statuses == [200] * 8
    assert await _slots(redis, third) == 0


async def test_refused_requests_let_a_leaked_count_expire(
    client: AsyncClient, owner: Member, redis: Redis
) -> None:
    key = f"ao:analytics:{owner.tenant_id}"
    await redis.set(key, 4, ex=3)
    assert (await call(client, owner, "overview")).status_code == 429
    assert 0 < await redis.ttl(key) <= 3


async def test_cancelled_requests_free_their_slot(
    client: AsyncClient, owner: Member, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = service._enter
    counted, reply = asyncio.Event(), asyncio.Event()

    async def enter(redis: Redis, key: str) -> bool:
        taken = await original(redis, key)
        counted.set()
        # Redis has counted the slot but the reply is not read yet: the cancel lands here.
        await reply.wait()
        return taken

    monkeypatch.setattr(service, "_enter", enter)
    task = asyncio.create_task(call(client, owner, "latency"))
    await asyncio.wait_for(counted.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    reply.set()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert await _slots(redis, owner) == 0


async def test_limiter_fails_open_without_redis(
    app: FastAPI, client: AsyncClient, owner: Member
) -> None:
    working = app.state.redis
    app.state.redis = Redis.from_url(DOWN_REDIS_URL.get_secret_value())
    try:
        for route in ROUTES:
            assert (await call(client, owner, route)).status_code == 200, route
    finally:
        await app.state.redis.aclose()
        app.state.redis = working


async def test_viewers_and_read_keys_only(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    read_key: dict[str, str],
    ingest_key: dict[str, str],
) -> None:
    viewer = await add_member("viewer")
    for route in ROUTES:
        assert (await call(client, viewer, route)).status_code == 200, route
        assert (await call(client, read_key, route)).status_code == 200, route
        assert (await call(client, ingest_key, route)).status_code == 403, route
        assert (await client.get(f"/api/v1/analytics/{route}")).status_code == 401, route
