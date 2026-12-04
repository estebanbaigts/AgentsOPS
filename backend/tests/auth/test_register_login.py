"""Register and login through the HTTP API, against the real database and Redis."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.config import Settings
from agentops_server.main import create_app
from agentops_server.modules.auth import service
from agentops_server.security import passwords
from agentops_server.security.rate_limit import (
    LOGIN_EMAIL,
    LOGIN_EMAIL_IP,
    LOGIN_IP,
    REGISTER_IP,
    Bucket,
    email_key,
)
from tests.conftest import DOWN_REDIS_URL, PASSWORD, FakeClock, bearer, register_user

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
EMAIL = "owner@example.com"


def _stable(response: Response) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    body.pop("request_id")
    return body


async def _login(client: AsyncClient, **body: Any) -> Response:
    return await client.post(LOGIN, json={"email": EMAIL, "password": PASSWORD, **body})


async def test_register_creates_owner_tenant_and_sets_cookie(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    response = await client.post(
        REGISTER,
        json={
            "email": "  Owner@Example.COM ",
            "password": PASSWORD,
            "display_name": "Ada",
            "tenant_name": "Acme Labs!",
        },
    )
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["token_type"] == "bearer"
    assert data["expires_in"] == 900
    assert data["access_token"]

    cookie = response.headers["set-cookie"]
    attributes = {part.strip().lower() for part in cookie.split(";")}
    assert cookie.startswith("agentops_refresh=")
    assert {"httponly", "secure", "samesite=strict", "path=/api/v1/auth"} <= attributes
    assert f"max-age={14 * 86400}" in attributes

    user = (await admin.execute(text("SELECT * FROM users"))).one()
    assert user.id == UUID(data["user_id"])
    assert user.email == EMAIL
    assert user.password_hash.startswith("$argon2id$")
    tenant = (await admin.execute(text("SELECT * FROM tenants"))).one()
    assert tenant.id == UUID(data["tenant_id"])
    assert tenant.name == "Acme Labs!"
    assert tenant.slug.startswith("acme-labs-")
    assert len(tenant.slug) == len("acme-labs-") + 6
    role = await admin.scalar(text("SELECT role FROM memberships"))
    assert role == "owner"
    actions = (await admin.scalars(text("SELECT action FROM audit_logs"))).all()
    assert actions == ["auth.register"]

    me = await client.get("/api/v1/auth/me", headers=bearer(data["access_token"]))
    assert me.status_code == 200


async def test_slug_of_a_name_without_letters(client: AsyncClient, admin: AsyncConnection) -> None:
    await register_user(client, tenant_name="!!! ???")
    slug = await admin.scalar(text("SELECT slug FROM tenants"))
    assert slug.startswith("tenant-")


@pytest.mark.parametrize("password", ["short", "password1234", "x" * 129])
async def test_register_rejects_weak_password(
    client: AsyncClient, admin: AsyncConnection, password: str
) -> None:
    response = await client.post(
        REGISTER, json={"email": EMAIL, "password": password, "tenant_name": "Acme"}
    )
    assert response.status_code == 422
    assert response.json()["type"].endswith("/weak_password")
    assert password not in response.text
    assert await admin.scalar(text("SELECT count(*) FROM users")) == 0


@pytest.mark.parametrize("email", ["not-an-email", "a@b", "a b@example.com", "x" * 250 + "@a.io"])
async def test_register_rejects_bad_email(client: AsyncClient, email: str) -> None:
    response = await client.post(
        REGISTER, json={"email": email, "password": PASSWORD, "tenant_name": "Acme"}
    )
    assert response.status_code == 422
    assert email not in response.text


async def test_register_duplicate_email_is_a_generic_409(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    await register_user(client)
    response = await client.post(
        REGISTER, json={"email": "OWNER@example.com", "password": PASSWORD, "tenant_name": "Two"}
    )
    assert response.status_code == 409
    assert response.json()["type"].endswith("/email_taken")
    assert await admin.scalar(text("SELECT count(*) FROM tenants")) == 1


async def test_login_success(client: AsyncClient, admin: AsyncConnection, clock: FakeClock) -> None:
    registered = await register_user(client)
    response = await _login(client, email=" OWNER@example.com")
    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {"access_token", "token_type", "expires_in"}
    assert response.cookies["agentops_refresh"] != registered["refresh_token"]
    me = await client.get("/api/v1/auth/me", headers=bearer(data["access_token"]))
    assert me.json()["data"]["tenant"]["id"] == registered["tenant_id"]
    assert await admin.scalar(text("SELECT last_login_at FROM users")) == clock()
    families = await admin.scalar(text("SELECT count(DISTINCT family_id) FROM refresh_tokens"))
    assert families == 2
    succeeded = await admin.scalar(
        text("SELECT tenant_id FROM audit_logs WHERE action = 'auth.login.succeeded'")
    )
    assert str(succeeded) == registered["tenant_id"]


async def test_wrong_password_and_unknown_email_look_identical(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    registered = await register_user(client)
    wrong = await _login(client, password="wrong password here")
    unknown = await _login(client, email="nobody@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert _stable(wrong) == _stable(unknown)
    assert wrong.json()["type"].endswith("/invalid_credentials")
    assert "set-cookie" not in wrong.headers

    rows = (
        await admin.execute(
            text(
                "SELECT tenant_id, target_id, details FROM audit_logs "
                "WHERE action = 'auth.login.failed' ORDER BY id"
            )
        )
    ).all()
    assert [(r.tenant_id, r.target_id) for r in rows] == [
        (None, registered["user_id"]),
        (None, None),
    ]
    assert "nobody@example.com" not in str(rows)
    assert "wrong password here" not in str(rows)


async def test_inactive_user_gets_the_same_401(client: AsyncClient, admin: AsyncConnection) -> None:
    await register_user(client)
    await admin.execute(text("UPDATE users SET is_active = false"))
    await admin.commit()
    inactive = await _login(client)
    unknown = await _login(client, email="nobody@example.com")
    assert inactive.status_code == 401
    assert _stable(inactive) == _stable(unknown)


async def test_tenant_selection_with_two_memberships(
    client: AsyncClient, admin: AsyncConnection, clock: FakeClock
) -> None:
    first = await register_user(client)
    other = await register_user(client, email="other@example.com", tenant_name="Other")
    await admin.execute(
        text(
            "INSERT INTO memberships (tenant_id, user_id, role, created_at) "
            "VALUES (:tenant, :user, 'member', :at)"
        ),
        {"tenant": other["tenant_id"], "user": first["user_id"], "at": clock.now},
    )
    await admin.commit()
    clock.advance(1)

    async def active_tenant(response: Response) -> tuple[str, str]:
        token = response.json()["data"]["access_token"]
        me = (await client.get("/api/v1/auth/me", headers=bearer(token))).json()["data"]
        return me["tenant"]["id"], me["role"]

    assert await active_tenant(await _login(client)) == (first["tenant_id"], "owner")
    chosen = await _login(client, tenant_id=other["tenant_id"])
    assert await active_tenant(chosen) == (other["tenant_id"], "member")

    not_member = await _login(client, tenant_id="00000000-0000-7000-8000-000000000000")
    assert not_member.status_code == 401
    assert not_member.json()["type"].endswith("/invalid_credentials")

    await admin.execute(
        text("UPDATE tenants SET deleted_at = now() WHERE id = :id"), {"id": first["tenant_id"]}
    )
    await admin.commit()
    assert (await active_tenant(await _login(client)))[0] == other["tenant_id"]


async def test_login_without_live_membership_is_403(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    await register_user(client)
    await admin.execute(text("UPDATE tenants SET deleted_at = now()"))
    await admin.commit()
    response = await _login(client)
    assert response.status_code == 403
    assert response.json()["type"].endswith("/no_active_tenant")


async def test_login_rehashes_outdated_hash(
    client: AsyncClient, admin: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await register_user(client)
    old_hash = await admin.scalar(text("SELECT password_hash FROM users"))
    monkeypatch.setattr(service, "needs_rehash", lambda _: True)
    assert (await _login(client)).status_code == 200
    new_hash = await admin.scalar(text("SELECT password_hash FROM users"))
    assert new_hash != old_hash
    monkeypatch.undo()
    assert (await _login(client)).status_code == 200


def _email_ip_key(email: str) -> str:
    return f"{email_key(email)}:127.0.0.1"


@pytest.mark.parametrize(
    ("bucket", "key_for"),
    [
        (LOGIN_IP, lambda _: "127.0.0.1"),
        (LOGIN_EMAIL_IP, _email_ip_key),
        (LOGIN_EMAIL, email_key),
    ],
)
@pytest.mark.parametrize("email", [EMAIL, "nobody@example.com"])
async def test_throttled_login_does_no_argon2_work(
    *,
    client: AsyncClient,
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    bucket: Bucket,
    key_for: Callable[[str], str],
    email: str,
    clock: FakeClock,
) -> None:
    await register_user(client)
    calls: list[str] = []
    real_verify, real_dummy = passwords.verify_password, passwords.verify_dummy

    def counting_verify(stored: str, password: str) -> bool:
        calls.append("verify")
        return real_verify(stored, password)

    def counting_dummy(password: str) -> None:
        calls.append("dummy")
        real_dummy(password)

    monkeypatch.setattr(service, "verify_password", counting_verify)
    monkeypatch.setattr(service, "verify_dummy", counting_dummy)

    for _ in range(bucket.limit):
        assert await app.state.rate_limiter.retry_after(bucket, key_for(email)) == 0
    response = await _login(client, email=email)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    assert calls == []
    # Control: once the window passes, the same login does reach the patched verifier.
    clock.advance(bucket.window_seconds)
    assert (await _login(client, email=email)).status_code in {200, 401}
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (LOGIN, {"email": EMAIL, "password": PASSWORD}),
        (REGISTER, {"email": EMAIL, "password": PASSWORD, "tenant_name": "Acme"}),
    ],
)
async def test_auth_buckets_fail_closed_without_redis(
    test_settings: Settings, clock: FakeClock, path: str, body: dict[str, str]
) -> None:
    app = create_app(test_settings.model_copy(update={"redis_url": DOWN_REDIS_URL}), clock=clock)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as ac:
        response = await ac.post(path, json=body)
    await app.state.redis.aclose()
    await app.state.db.dispose()
    assert response.status_code == 503
    assert response.json()["type"].endswith("/rate_limiter_unavailable")


async def test_busy_hashing_is_503_with_retry_after(
    client: AsyncClient, admin: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def busy(*_: object) -> None:
        raise passwords.HashingBusyError

    monkeypatch.setattr(service, "run_bounded", busy)
    response = await client.post(
        REGISTER, json={"email": EMAIL, "password": PASSWORD, "tenant_name": "Acme"}
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert await admin.scalar(text("SELECT count(*) FROM users")) == 0


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (REGISTER, {"email": "a\u0000@example.com", "password": PASSWORD, "tenant_name": "Acme"}),
        (REGISTER, {"email": EMAIL, "password": PASSWORD, "tenant_name": "Ac\u0000me"}),
        (REGISTER, {"email": EMAIL, "password": PASSWORD, "tenant_name": "Ac\u001fme"}),
        (
            REGISTER,
            {
                "email": EMAIL,
                "password": PASSWORD,
                "tenant_name": "Acme",
                "display_name": "A\u0000",
            },
        ),
        (LOGIN, {"email": "a\u0000@example.com", "password": PASSWORD}),
    ],
)
async def test_control_characters_are_rejected_before_the_database(
    client: AsyncClient, admin: AsyncConnection, path: str, body: dict[str, str]
) -> None:
    response = await client.post(path, json=body)
    assert response.status_code == 422
    assert await admin.scalar(text("SELECT count(*) FROM users")) == 0


def _client_at(app: FastAPI, ip: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(ip, 4242)), base_url="https://testserver"
    )


async def test_ipv6_clients_share_the_register_bucket_per_64(app: FastAPI) -> None:
    for index in range(REGISTER_IP.limit):
        async with _client_at(app, f"2001:db8:1:2::{index + 1:x}") as ac:
            await register_user(ac, email=f"u{index}@example.com")
    body = {"email": "late@example.com", "password": PASSWORD, "tenant_name": "Acme"}
    async with _client_at(app, "2001:db8:1:2:ffff::1") as ac:
        assert (await ac.post(REGISTER, json=body)).status_code == 429
    async with _client_at(app, "2001:db8:1:3::1") as ac:
        assert (await ac.post(REGISTER, json=body)).status_code == 201


async def test_rejected_login_uses_up_no_other_bucket(
    client: AsyncClient, app: FastAPI, redis: Redis
) -> None:
    for _ in range(LOGIN_EMAIL.limit):
        assert await app.state.rate_limiter.retry_after(LOGIN_EMAIL, email_key(EMAIL)) == 0
    for _ in range(3):
        assert (await _login(client)).status_code == 429
    assert await redis.zcard("ao:rl:login_ip:127.0.0.1") == 0
    assert await redis.zcard(f"ao:rl:login_email_ip:{_email_ip_key(EMAIL)}") == 0
