"""Logout, logout-all, password change, tenant switch, /me and principal resolution."""

from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.config import Settings
from agentops_server.security.principal import CACHE_PREFIX
from agentops_server.security.rate_limit import CHANGE_PASSWORD_USER
from agentops_server.security.tokens import issue_access_token
from tests.conftest import (
    DOWN_REDIS_URL,
    PASSWORD,
    REFRESH_HEADERS,
    FakeClock,
    bearer,
    post_with_cookie,
    register_user,
)

ME = "/api/v1/auth/me"
NEW_PASSWORD = "an entirely new passphrase"


async def _login(client: AsyncClient, password: str = PASSWORD, **extra: Any) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": password, **extra}
    )
    assert response.status_code == 200, response.text
    return {
        "access": response.json()["data"]["access_token"],
        "refresh": response.cookies["agentops_refresh"],
    }


async def _refresh_status(client: AsyncClient, token: str) -> int:
    response = await post_with_cookie(client, "/api/v1/auth/refresh", token, REFRESH_HEADERS)
    return response.status_code


async def _add_membership(
    admin: AsyncConnection, tenant_id: str, user_id: str, role: str, clock: FakeClock
) -> None:
    await admin.execute(
        text(
            "INSERT INTO memberships (tenant_id, user_id, role, created_at) "
            "VALUES (:tenant, :user, :role, :at)"
        ),
        {"tenant": tenant_id, "user": user_id, "role": role, "at": clock.now},
    )
    await admin.commit()


async def test_missing_or_malformed_authorization(client: AsyncClient) -> None:
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"}):
        response = await client.get(ME, headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    garbage = await client.get(ME, headers=bearer("not.a.jwt"))
    assert garbage.status_code == 401


async def test_access_token_expires(client: AsyncClient, clock: FakeClock) -> None:
    access = (await _login_after_register(client))["access"]
    clock.advance(900)
    assert (await client.get(ME, headers=bearer(access))).status_code == 401


async def _login_after_register(client: AsyncClient) -> dict[str, str]:
    await register_user(client)
    return await _login(client)


async def test_me_content(client: AsyncClient, admin: AsyncConnection, clock: FakeClock) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "owner@example.com",
            "password": PASSWORD,
            "display_name": "Ada",
            "tenant_name": "Acme",
        },
    )
    data = response.json()["data"]
    other = await register_user(client, email="other@example.com", tenant_name="Other Co")
    clock.advance(1)
    await _add_membership(admin, other["tenant_id"], data["user_id"], "viewer", clock)

    me = (await client.get(ME, headers=bearer(data["access_token"]))).json()["data"]
    slugs: dict[str, str] = dict(
        (await admin.execute(text("SELECT id::text, slug FROM tenants"))).all()
    )
    assert me == {
        "user": {"id": data["user_id"], "email": "owner@example.com", "display_name": "Ada"},
        "tenant": {"id": data["tenant_id"], "name": "Acme", "slug": slugs[data["tenant_id"]]},
        "role": "owner",
        "memberships": [
            {
                "tenant_id": data["tenant_id"],
                "name": "Acme",
                "slug": slugs[data["tenant_id"]],
                "role": "owner",
            },
            {
                "tenant_id": other["tenant_id"],
                "name": "Other Co",
                "slug": slugs[other["tenant_id"]],
                "role": "viewer",
            },
        ],
    }


async def test_logout_revokes_only_the_current_family(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    await register_user(client)
    one, two = await _login(client), await _login(client)
    response = await post_with_cookie(
        client, "/api/v1/auth/logout", one["refresh"], bearer(one["access"])
    )
    assert response.status_code == 204
    assert 'agentops_refresh=""' in response.headers["set-cookie"]
    assert await _refresh_status(client, one["refresh"]) == 401
    assert await _refresh_status(client, two["refresh"]) == 200
    actions = (await admin.scalars(text("SELECT action FROM audit_logs"))).all()
    assert "auth.logout" in actions


async def test_logout_ignores_another_users_cookie(client: AsyncClient) -> None:
    victim = await register_user(client, email="victim@example.com")
    await register_user(client)
    me = await _login(client)
    response = await post_with_cookie(
        client, "/api/v1/auth/logout", victim["refresh_token"], bearer(me["access"])
    )
    assert response.status_code == 204
    assert await _refresh_status(client, victim["refresh_token"]) == 200


async def test_logout_all_rejects_old_tokens_within_cache_ttl(
    client: AsyncClient, admin: AsyncConnection, app: FastAPI
) -> None:
    await register_user(client)
    one, two = await _login(client), await _login(client)
    # Prime the principal cache, so only the invalidation can reject the old token.
    assert (await client.get(ME, headers=bearer(one["access"]))).status_code == 200
    assert [key async for key in app.state.redis.scan_iter(match=f"{CACHE_PREFIX}*")]

    response = await client.post("/api/v1/auth/logout-all", headers=bearer(one["access"]))
    assert response.status_code == 204
    assert (await client.get(ME, headers=bearer(one["access"]))).status_code == 401
    assert (await client.get(ME, headers=bearer(two["access"]))).status_code == 401
    assert await _refresh_status(client, one["refresh"]) == 401
    assert await _refresh_status(client, two["refresh"]) == 401
    assert await admin.scalar(text("SELECT token_version FROM users")) == 1
    assert (await client.get(ME, headers=bearer((await _login(client))["access"]))).is_success


async def test_change_password(client: AsyncClient, admin: AsyncConnection) -> None:
    await register_user(client)
    old = await _login(client)
    assert (await client.get(ME, headers=bearer(old["access"]))).status_code == 200

    response = await client.post(
        "/api/v1/auth/change-password",
        headers=bearer(old["access"]),
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert response.status_code == 200
    new_access = response.json()["data"]["access_token"]
    new_refresh = response.cookies["agentops_refresh"]

    assert (await client.get(ME, headers=bearer(old["access"]))).status_code == 401
    assert (await client.get(ME, headers=bearer(new_access))).status_code == 200
    assert await _refresh_status(client, old["refresh"]) == 401
    assert await _refresh_status(client, new_refresh) == 200
    failed = await client.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
    )
    assert failed.status_code == 401
    await _login(client, NEW_PASSWORD)
    actions = (await admin.scalars(text("SELECT action FROM audit_logs"))).all()
    assert "auth.password.changed" in actions


async def test_change_password_failures(client: AsyncClient, app: FastAPI) -> None:
    registered = await register_user(client)
    headers = bearer(registered["access_token"])
    wrong = await client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"current_password": "not my password", "new_password": NEW_PASSWORD},
    )
    assert wrong.status_code == 403
    assert wrong.json()["type"].endswith("/invalid_password")
    weak = await client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": "short"},
    )
    assert weak.status_code == 422
    assert weak.json()["type"].endswith("/weak_password")

    for _ in range(CHANGE_PASSWORD_USER.limit):
        await app.state.rate_limiter.retry_after(CHANGE_PASSWORD_USER, registered["user_id"])
    throttled = await client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert throttled.status_code == 429
    assert "retry-after" in throttled.headers


async def test_switch_tenant(client: AsyncClient, admin: AsyncConnection, clock: FakeClock) -> None:
    mine = await register_user(client)
    other = await register_user(client, email="other@example.com", tenant_name="Other")
    stranger = await register_user(client, email="stranger@example.com", tenant_name="Far")
    await _add_membership(admin, other["tenant_id"], mine["user_id"], "admin", clock)

    response = await post_with_cookie(
        client,
        "/api/v1/auth/switch-tenant",
        mine["refresh_token"],
        bearer(mine["access_token"]),
        json={"tenant_id": other["tenant_id"]},
    )
    assert response.status_code == 200
    access = response.json()["data"]["access_token"]
    me = (await client.get(ME, headers=bearer(access))).json()["data"]
    assert (me["tenant"]["id"], me["role"]) == (other["tenant_id"], "admin")
    assert await _refresh_status(client, mine["refresh_token"]) == 401
    assert await _refresh_status(client, response.cookies["agentops_refresh"]) == 200
    audited = await admin.scalar(
        text("SELECT tenant_id::text FROM audit_logs WHERE action = 'auth.tenant.switched'")
    )
    assert audited == other["tenant_id"]

    for target in (stranger["tenant_id"], "00000000-0000-7000-8000-000000000000"):
        denied = await client.post(
            "/api/v1/auth/switch-tenant", headers=bearer(access), json={"tenant_id": target}
        )
        assert denied.status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM memberships",
        "UPDATE users SET is_active = false",
        "UPDATE tenants SET deleted_at = now()",
    ],
)
async def test_access_token_needs_live_membership(
    client: AsyncClient, admin: AsyncConnection, change: str
) -> None:
    registered = await register_user(client)
    await admin.execute(text(change))
    await admin.commit()
    response = await client.get(ME, headers=bearer(registered["access_token"]))
    assert response.status_code == 401


async def test_forged_token_version_is_rejected(
    client: AsyncClient, test_settings: Settings, clock: FakeClock
) -> None:
    registered = await register_user(client)
    secret = test_settings.jwt_secret.get_secret_value().encode()
    user_id, tenant_id = UUID(registered["user_id"]), UUID(registered["tenant_id"])
    forged = issue_access_token(secret, user_id, tenant_id, 7, now=int(clock().timestamp()))
    assert (await client.get(ME, headers=bearer(forged))).status_code == 401


async def test_principal_cache_falls_back_to_the_database(
    client: AsyncClient, app: FastAPI
) -> None:
    registered = await register_user(client)
    working = app.state.redis
    app.state.redis = Redis.from_url(DOWN_REDIS_URL.get_secret_value())
    try:
        response = await client.get(ME, headers=bearer(registered["access_token"]))
        # Logout-all must still succeed when the cache cannot be invalidated.
        logout_all = await client.post(
            "/api/v1/auth/logout-all", headers=bearer(registered["access_token"])
        )
    finally:
        await app.state.redis.aclose()
        app.state.redis = working
    assert response.status_code == 200
    assert logout_all.status_code == 204
