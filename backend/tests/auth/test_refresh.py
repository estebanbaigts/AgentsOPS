"""Refresh token rotation, reuse detection and the 30 second grace for concurrent tabs."""

import asyncio

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.security.tokens import hash_opaque_token
from tests.conftest import REFRESH_HEADERS, FakeClock, bearer, post_with_cookie, register_user

REFRESH = "/api/v1/auth/refresh"


async def _refresh(client: AsyncClient, token: str) -> Response:
    return await post_with_cookie(client, REFRESH, token, REFRESH_HEADERS)


def _new_token(response: Response) -> str:
    assert response.status_code == 200, response.text
    return response.cookies["agentops_refresh"]


def _clears_cookie(response: Response) -> bool:
    cookie = response.headers.get("set-cookie", "")
    return cookie.startswith('agentops_refresh="";') and "Max-Age=0" in cookie


async def _revoked_rows(admin: AsyncConnection) -> list[bool]:
    rows = await admin.scalars(
        text("SELECT revoked_at IS NOT NULL FROM refresh_tokens ORDER BY created_at, id")
    )
    return list(rows.all())


async def test_rotation_with_the_cookie_jar(client: AsyncClient, admin: AsyncConnection) -> None:
    registered = await register_user(client)
    # The jar holds the Secure cookie from register and sends it back over https.
    response = await client.post(REFRESH, headers=REFRESH_HEADERS)
    second = _new_token(response)
    assert second != registered["refresh_token"]
    access = response.json()["data"]["access_token"]
    assert (await client.get("/api/v1/auth/me", headers=bearer(access))).status_code == 200

    old = (
        await admin.execute(
            text("SELECT * FROM refresh_tokens WHERE token_hash = :h"),
            {"h": hash_opaque_token(registered["refresh_token"])},
        )
    ).one()
    new = (
        await admin.execute(
            text("SELECT * FROM refresh_tokens WHERE token_hash = :h"),
            {"h": hash_opaque_token(second)},
        )
    ).one()
    assert old.rotated_at is not None
    assert old.replaced_by == new.id
    assert new.family_id == old.family_id
    assert new.revoked_at is None
    assert str(new.ip) == "127.0.0.1"


async def test_reuse_after_grace_revokes_family_and_audits(
    client: AsyncClient, admin: AsyncConnection, clock: FakeClock
) -> None:
    first = (await register_user(client))["refresh_token"]
    second = _new_token(await _refresh(client, first))
    clock.advance(31)
    reused = await _refresh(client, first)
    assert reused.status_code == 401
    assert _clears_cookie(reused)
    assert await _revoked_rows(admin) == [True, True]
    assert (await _refresh(client, second)).status_code == 401
    count = await admin.scalar(
        text("SELECT count(*) FROM audit_logs WHERE action = 'auth.refresh.reuse_detected'")
    )
    assert count == 1


async def test_previous_token_within_grace_is_409_without_revocation(
    client: AsyncClient, admin: AsyncConnection, clock: FakeClock
) -> None:
    first = (await register_user(client))["refresh_token"]
    second = _new_token(await _refresh(client, first))
    clock.advance(29)
    retried = await _refresh(client, first)
    assert retried.status_code == 409
    assert retried.json()["type"].endswith("/refresh_in_progress")
    assert "set-cookie" not in retried.headers
    assert await _revoked_rows(admin) == [False, False]
    _new_token(await _refresh(client, second))


async def test_older_token_within_grace_is_reuse(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    first = (await register_user(client))["refresh_token"]
    second = _new_token(await _refresh(client, first))
    _new_token(await _refresh(client, second))
    assert (await _refresh(client, first)).status_code == 401
    assert await _revoked_rows(admin) == [True, True, True]


async def test_concurrent_refreshes_give_one_success_and_one_409(
    client: AsyncClient, admin: AsyncConnection
) -> None:
    token = (await register_user(client))["refresh_token"]
    cookie = {"Cookie": f"agentops_refresh={token}", **REFRESH_HEADERS}
    client.cookies.clear()
    responses = await asyncio.gather(
        client.post(REFRESH, headers=cookie), client.post(REFRESH, headers=cookie)
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert await _revoked_rows(admin) == [False, False]


async def test_refresh_requires_the_client_header(client: AsyncClient) -> None:
    token = (await register_user(client))["refresh_token"]
    response = await post_with_cookie(client, REFRESH, token)
    assert response.status_code == 403
    assert response.json()["type"].endswith("/csrf")
    wrong = await post_with_cookie(client, REFRESH, token, {"X-AgentOps-Client": "sdk"})
    assert wrong.status_code == 403


async def test_refresh_without_cookie_or_with_unknown_token(client: AsyncClient) -> None:
    missing = await client.post(REFRESH, headers=REFRESH_HEADERS)
    assert missing.status_code == 401
    assert _clears_cookie(missing)
    unknown = await _refresh(client, "not-a-token")
    assert unknown.status_code == 401
    assert _clears_cookie(unknown)


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM memberships",
        "UPDATE users SET is_active = false",
        "UPDATE tenants SET deleted_at = now()",
    ],
)
async def test_refresh_after_access_loss_revokes_the_family(
    client: AsyncClient, admin: AsyncConnection, change: str
) -> None:
    token = (await register_user(client))["refresh_token"]
    await admin.execute(text(change))
    await admin.commit()
    response = await _refresh(client, token)
    assert response.status_code == 401
    assert _clears_cookie(response)
    assert await _revoked_rows(admin) == [True]


async def test_expired_refresh_token(
    client: AsyncClient, admin: AsyncConnection, clock: FakeClock
) -> None:
    token = (await register_user(client))["refresh_token"]
    clock.advance(14 * 86400)
    response = await _refresh(client, token)
    assert response.status_code == 401
    assert _clears_cookie(response)
    assert await _revoked_rows(admin) == [False]
