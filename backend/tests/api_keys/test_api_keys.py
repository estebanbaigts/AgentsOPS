"""The /api-keys admin endpoints and API key authentication, through the HTTP API."""

import base64
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated, Any

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.config import Settings
from agentops_server.main import create_app
from agentops_server.security.principal import Authorize, Principal
from tests.conftest import PASSWORD, FakeClock, bearer, register_user

KEYS = "/api/v1/api-keys"
READ_ROUTE = "/api/v1/test-only/read"


def mount_read_route(app: FastAPI) -> None:
    @app.get(READ_ROUTE)
    async def read(
        principal: Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))],
    ) -> dict[str, Any]:
        return {"kind": principal.kind, "tenant_id": str(principal.tenant_id)}


@pytest.fixture
async def owner(client: AsyncClient, app: FastAPI) -> dict[str, Any]:
    mount_read_route(app)
    registered = await register_user(client)
    return {**registered, "headers": bearer(registered["access_token"])}


async def _create(client: AsyncClient, headers: dict[str, str], **body: Any) -> dict[str, Any]:
    response = await client.post(
        KEYS, headers=headers, json={"name": "ci", "scopes": ["read"], **body}
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def _stable(response: Response) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    body.pop("request_id")
    return body


async def test_create_shows_the_key_once(
    client: AsyncClient, owner: dict[str, Any], admin: AsyncConnection, clock: FakeClock
) -> None:
    created = await _create(
        client, owner["headers"], name="  ingest bot ", scopes=["ingest", "read"]
    )
    key = created["key"]
    assert key.startswith(f"aok_{created['prefix']}_")
    assert created["name"] == "ingest bot"
    assert created["scopes"] == ["ingest", "read"]
    assert created["expires_at"] is None

    listing = await client.get(KEYS, headers=owner["headers"])
    assert listing.status_code == 200
    [item] = listing.json()["data"]
    assert item["id"] == created["id"]
    assert "key" not in item
    assert "secret_hash" not in item
    assert "pepper_version" not in item
    assert key not in listing.text
    assert item["created_by"] == owner["user_id"]

    audit = (
        await admin.execute(text("SELECT * FROM audit_logs WHERE action = 'api_key.created'"))
    ).one()
    assert audit.target_id == created["id"]
    assert str(audit.tenant_id) == owner["tenant_id"]
    assert key.split("_")[2] not in json.dumps(audit.details)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "", "scopes": ["read"]},
        {"name": "x" * 101, "scopes": ["read"]},
        {"name": "ci", "scopes": []},
        {"name": "ci", "scopes": ["admin"]},
        {"name": "ci", "scopes": ["read", "read"]},
        {"name": "ci", "scopes": ["read"], "expires_at": "2020-01-01T00:00:00Z"},
        {"name": "ci", "scopes": ["read"], "expires_at": "2999-01-01T00:00:00"},
        {"name": "ci", "scopes": ["read"], "expires_at": "9999-12-31T23:59:59-01:00"},
        {"name": "k\u0000", "scopes": ["read"]},
        {"name": "k\u001b", "scopes": ["read"]},
    ],
)
async def test_create_validation(
    client: AsyncClient, owner: dict[str, Any], body: dict[str, Any]
) -> None:
    response = await client.post(KEYS, headers=owner["headers"], json=body)
    assert response.status_code == 422


async def test_list_pagination_and_cursor_validation(
    client: AsyncClient, owner: dict[str, Any], clock: FakeClock
) -> None:
    created = []
    for index in range(5):
        created.append((await _create(client, owner["headers"], name=f"k{index}"))["id"])
        # Two keys share each timestamp, so the id breaks the tie.
        if index % 2:
            clock.advance(1)
    expected = [
        item["id"]
        for item in sorted(
            ({"id": key_id, "at": i // 2} for i, key_id in enumerate(created)),
            key=lambda item: (item["at"], item["id"]),
            reverse=True,
        )
    ]

    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        body = (await client.get(KEYS, headers=owner["headers"], params=params)).json()
        assert body["meta"]["limit"] == 2
        seen += [item["id"] for item in body["data"]]
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            break
    assert seen == expected

    default = (await client.get(KEYS, headers=owner["headers"])).json()
    assert default["meta"] == {"next_cursor": None, "limit": 50}

    def b64(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode()

    for bad in [
        "!!!",
        b64(b"not json"),
        b64(b'{"a": 1}'),
        b64(b'["2026-01-01T00:00:00", "00000000-0000-7000-8000-000000000000"]'),
        b64(b'["2026-01-01T00:00:00Z", "nope"]'),
        b64(b"[1, 2, 3]"),
        b64(b'["2026-01-01T00:00:00Z", 5]'),
        b64(b'["2026-01-01T00:00:00Z", ["a"]]'),
        b64(b'["0001-01-01T00:00:00+14:00", "00000000-0000-7000-8000-000000000000"]'),
        b64(b'["9999-12-31T23:59:59-14:00", "00000000-0000-7000-8000-000000000000"]'),
        "x" * 300,
    ]:
        response = await client.get(KEYS, headers=owner["headers"], params={"cursor": bad})
        assert response.status_code == 422, bad
    for limit in (0, 201):
        response = await client.get(KEYS, headers=owner["headers"], params={"limit": limit})
        assert response.status_code == 422


async def test_revoke_is_idempotent_and_audited_once(
    client: AsyncClient, owner: dict[str, Any], admin: AsyncConnection
) -> None:
    created = await _create(client, owner["headers"])
    for _ in range(2):
        response = await client.delete(f"{KEYS}/{created['id']}", headers=owner["headers"])
        assert response.status_code == 204
    listed = (await client.get(KEYS, headers=owner["headers"])).json()["data"]
    assert listed[0]["revoked_at"] is not None
    count = await admin.scalar(
        text("SELECT count(*) FROM audit_logs WHERE action = 'api_key.revoked'")
    )
    assert count == 1
    used = await client.get(READ_ROUTE, headers=bearer(created["key"]))
    assert used.status_code == 401


async def test_other_tenants_key_is_404(client: AsyncClient, owner: dict[str, Any]) -> None:
    created = await _create(client, owner["headers"])
    other = await register_user(client, email="other@example.com", tenant_name="Other")
    for key_id in (created["id"], "00000000-0000-7000-8000-000000000000"):
        response = await client.delete(f"{KEYS}/{key_id}", headers=bearer(other["access_token"]))
        assert response.status_code == 404
    listed = (await client.get(KEYS, headers=bearer(other["access_token"]))).json()["data"]
    assert listed == []
    assert (await client.get(READ_ROUTE, headers=bearer(created["key"]))).status_code == 200


async def test_member_role_is_403(
    client: AsyncClient, owner: dict[str, Any], admin: AsyncConnection, clock: FakeClock
) -> None:
    member = await register_user(client, email="member@example.com", tenant_name="Mine")
    await admin.execute(
        text(
            "INSERT INTO memberships (tenant_id, user_id, role, created_at) "
            "VALUES (:tenant, :user, 'member', :at)"
        ),
        {"tenant": owner["tenant_id"], "user": member["user_id"], "at": clock.now},
    )
    await admin.commit()
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "member@example.com", "password": PASSWORD, "tenant_id": owner["tenant_id"]},
    )
    headers = bearer(login.json()["data"]["access_token"])
    assert (await client.get(KEYS, headers=headers)).status_code == 403
    assert (
        await client.post(KEYS, headers=headers, json={"name": "x", "scopes": ["read"]})
    ).status_code == 403
    # The member reads with a user token on the read route.
    assert (await client.get(READ_ROUTE, headers=headers)).status_code == 200


async def test_api_key_principal(client: AsyncClient, owner: dict[str, Any]) -> None:
    key = (await _create(client, owner["headers"], scopes=["read"]))["key"]
    ingest_only = (await _create(client, owner["headers"], scopes=["ingest"]))["key"]

    response = await client.get(READ_ROUTE, headers=bearer(key))
    assert response.status_code == 200
    assert response.json() == {"kind": "api_key", "tenant_id": owner["tenant_id"]}
    assert (await client.get(READ_ROUTE, headers=bearer(ingest_only))).status_code == 403

    client.cookies.clear()
    cookie = {"Cookie": f"agentops_refresh={owner['refresh_token']}", "X-AgentOps-Client": "web"}
    for path, body in [
        (
            "/api/v1/auth/register",
            {"email": "new@example.com", "password": PASSWORD, "tenant_name": "B"},
        ),
        ("/api/v1/auth/login", {"email": "owner@example.com", "password": PASSWORD}),
        ("/api/v1/auth/refresh", None),
    ]:
        refused = await client.post(path, headers={**bearer(key), **cookie}, json=body)
        assert refused.status_code == 403, path

    for method, path in [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/logout-all"),
        ("GET", KEYS),
        ("POST", KEYS),
    ]:
        refused = await client.request(
            method, path, headers=bearer(key), json={"name": "x", "scopes": ["read"]}
        )
        assert refused.status_code == 403, path


async def test_bad_api_keys_get_identical_401s(
    client: AsyncClient, owner: dict[str, Any], admin: AsyncConnection, clock: FakeClock
) -> None:
    good = await _create(client, owner["headers"])
    revoked = await _create(client, owner["headers"])
    await client.delete(f"{KEYS}/{revoked['id']}", headers=owner["headers"])
    expiring = await _create(
        client, owner["headers"], expires_at=(clock.now + timedelta(seconds=10)).isoformat()
    )
    prefix, secret = good["key"].split("_")[1:]
    wrong_secret = f"aok_{prefix}_{'0' * 64 if secret != '0' * 64 else '1' * 64}"
    unknown_prefix = f"aok_zzzzzzzz_{secret}"
    malformed = f"aok_{prefix}_{secret[:-1]}"
    assert (await client.get(READ_ROUTE, headers=bearer(expiring["key"]))).status_code == 200
    clock.advance(10)

    responses = [
        await client.get(READ_ROUTE, headers=bearer(raw))
        for raw in (wrong_secret, revoked["key"], expiring["key"], unknown_prefix, malformed)
    ]
    assert {r.status_code for r in responses} == {401}
    assert all(r.headers["www-authenticate"] == "Bearer" for r in responses)
    assert len({json.dumps(_stable(r), sort_keys=True) for r in responses}) == 1

    await admin.execute(text("UPDATE tenants SET deleted_at = now()"))
    await admin.commit()
    deleted = await client.get(READ_ROUTE, headers=bearer(good["key"]))
    assert _stable(deleted) == _stable(responses[0])


async def test_last_used_at_is_written_at_most_once_a_minute(
    client: AsyncClient, owner: dict[str, Any], admin: AsyncConnection, clock: FakeClock
) -> None:
    created = await _create(client, owner["headers"])

    async def use() -> Any:
        assert (await client.get(READ_ROUTE, headers=bearer(created["key"]))).status_code == 200
        return await admin.scalar(text("SELECT last_used_at FROM api_keys"))

    first = clock.now
    assert await use() == first
    clock.advance(59)
    assert await use() == first
    clock.advance(1)
    assert await use() == first + timedelta(seconds=60)


@pytest.fixture
async def rotated_client(
    test_settings: Settings, clock: FakeClock, app: FastAPI
) -> AsyncIterator[AsyncClient]:
    """A second app whose peppers add version 2, sharing the database and Redis."""
    peppers = {**test_settings.api_key_peppers, 2: SecretStr("p" * 40)}
    rotated = create_app(test_settings.model_copy(update={"api_key_peppers": peppers}), clock=clock)
    mount_read_route(rotated)
    transport = ASGITransport(app=rotated)
    async with AsyncClient(transport=transport, base_url="https://testserver") as ac:
        yield ac
    await rotated.state.redis.aclose()
    await rotated.state.db.dispose()


async def test_pepper_rotation_rehashes_on_use(
    client: AsyncClient,
    owner: dict[str, Any],
    admin: AsyncConnection,
    rotated_client: AsyncClient,
) -> None:
    created = await _create(client, owner["headers"])
    before = (await admin.execute(text("SELECT secret_hash, pepper_version FROM api_keys"))).one()
    assert before.pepper_version == 1

    for _ in range(2):
        response = await rotated_client.get(READ_ROUTE, headers=bearer(created["key"]))
        assert response.status_code == 200
    after = (await admin.execute(text("SELECT secret_hash, pepper_version FROM api_keys"))).one()
    assert after.pepper_version == 2
    assert after.secret_hash != before.secret_hash
    # The old app no longer knows pepper 2, so the rehashed key fails there.
    assert (await client.get(READ_ROUTE, headers=bearer(created["key"]))).status_code == 401
