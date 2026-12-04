"""Refresh rotation and login racing against revocation, with a refresh paused mid transaction."""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.modules.auth import service
from agentops_server.security import passwords, principal
from tests.conftest import (
    PASSWORD,
    REFRESH_HEADERS,
    FakeClock,
    bearer,
    post_with_cookie,
    register_user,
)

REFRESH = "/api/v1/auth/refresh"
NEW_PASSWORD = "a brand new long passphrase 42"


def _pause_first_refresh(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Pauses the first refresh after it took its locks, before it inserts the successor."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = principal.fetch_membership_state
    calls = [0]

    async def paused(*args: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            await release.wait()
        return await original(*args)

    monkeypatch.setattr(service, "fetch_membership_state", paused)
    return entered, release


async def _wait_for_lock_waiter(admin: AsyncConnection) -> None:
    for _ in range(200):
        waiting = await admin.scalar(
            text(
                "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE NOT l.granted AND a.datname = current_database()"
            )
        )
        await admin.rollback()
        if waiting:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the revoker never waited on a lock")


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver")


def _logout_all(c: AsyncClient, reg: dict[str, Any]) -> Any:
    return c.post("/api/v1/auth/logout-all", headers=bearer(reg["access_token"]))


def _change_password(c: AsyncClient, reg: dict[str, Any]) -> Any:
    return c.post(
        "/api/v1/auth/change-password",
        headers=bearer(reg["access_token"]),
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )


def _logout(c: AsyncClient, reg: dict[str, Any]) -> Any:
    return post_with_cookie(
        c, "/api/v1/auth/logout", reg["refresh_token"], bearer(reg["access_token"])
    )


def _switch(c: AsyncClient, reg: dict[str, Any]) -> Any:
    return post_with_cookie(
        c,
        "/api/v1/auth/switch-tenant",
        reg["refresh_token"],
        bearer(reg["access_token"]),
        json={"tenant_id": reg["tenant_id"]},
    )


@pytest.mark.parametrize("revoke", [_logout_all, _change_password, _logout, _switch])
async def test_revocation_catches_a_refresh_in_flight(
    app: FastAPI,
    admin: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    revoke: Callable[[AsyncClient, dict[str, Any]], Any],
) -> None:
    async with _client(app) as c1, _client(app) as c2, _client(app) as c3:
        reg = await register_user(c1)
        entered, release = _pause_first_refresh(monkeypatch)
        refreshing = asyncio.create_task(
            post_with_cookie(c1, REFRESH, reg["refresh_token"], REFRESH_HEADERS)
        )
        await entered.wait()
        revoking = asyncio.create_task(revoke(c2, reg))
        await _wait_for_lock_waiter(admin)
        release.set()
        refreshed: Response = await refreshing
        revoked: Response = await revoking
        assert revoked.status_code in {200, 204}
        assert refreshed.status_code == 200
        survivor = refreshed.cookies["agentops_refresh"]
        assert (await post_with_cookie(c3, REFRESH, survivor, REFRESH_HEADERS)).status_code == 401


async def test_reuse_detection_revokes_a_token_rotated_concurrently(
    app: FastAPI, admin: AsyncConnection, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _client(app) as c1, _client(app) as c2, _client(app) as c3:
        reg = await register_user(c1)
        r0 = reg["refresh_token"]
        r1 = (await post_with_cookie(c1, REFRESH, r0, REFRESH_HEADERS)).cookies["agentops_refresh"]
        clock.advance(31)
        entered, release = _pause_first_refresh(monkeypatch)
        legit = asyncio.create_task(post_with_cookie(c1, REFRESH, r1, REFRESH_HEADERS))
        await entered.wait()
        replay = asyncio.create_task(post_with_cookie(c2, REFRESH, r0, REFRESH_HEADERS))
        await _wait_for_lock_waiter(admin)
        release.set()
        legit_response: Response = await legit
        assert (await replay).status_code == 401
        assert legit_response.status_code == 200
        r2 = legit_response.cookies["agentops_refresh"]
        assert (await post_with_cookie(c3, REFRESH, r2, REFRESH_HEADERS)).status_code == 401
        live = await admin.scalar(
            text("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL")
        )
        assert live == 0


def _pause_first_verify(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Pauses the first login right after its password check, before its final write."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = service._hashing
    verified = [0]

    async def paused(fn: Any, *args: Any) -> Any:
        result = await original(fn, *args)
        if fn is passwords.verify_password:
            verified[0] += 1
            if verified[0] == 1:
                entered.set()
                await release.wait()
        return result

    monkeypatch.setattr(service, "_hashing", paused)
    return entered, release


async def test_login_with_the_old_password_loses_to_a_password_change(
    app: FastAPI, admin: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _client(app) as c1, _client(app) as c2:
        reg = await register_user(c1)
        entered, release = _pause_first_verify(monkeypatch)
        attempt = asyncio.create_task(
            c1.post("/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD})
        )
        await entered.wait()
        assert (await _change_password(c2, reg)).status_code == 200
        release.set()
        login: Response = await attempt
        assert login.status_code == 401
        assert login.json()["type"].endswith("/invalid_credentials")
        assert "agentops_refresh" not in login.cookies
        reasons = (
            await admin.scalars(
                text("SELECT details->>'reason' FROM audit_logs WHERE action = 'auth.login.failed'")
            )
        ).all()
        assert reasons == ["stale_password"]
        # Only the session change-password issued is live.
        live = await admin.scalar(
            text("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NULL")
        )
        assert live == 1


async def test_overlapping_logins_both_succeed_while_rehashing(
    app: FastAPI, admin: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = {"email": "owner@example.com", "password": PASSWORD}
    async with _client(app) as c1, _client(app) as c2:
        await register_user(c1)
        monkeypatch.setattr(service, "needs_rehash", lambda _hash: True)
        entered, release = _pause_first_verify(monkeypatch)
        first = asyncio.create_task(c1.post("/api/v1/auth/login", json=login))
        await entered.wait()
        assert (await c2.post("/api/v1/auth/login", json=login)).status_code == 200
        release.set()
        assert (await first).status_code == 200
        failed = await admin.scalar(
            text("SELECT count(*) FROM audit_logs WHERE action = 'auth.login.failed'")
        )
        assert failed == 0
