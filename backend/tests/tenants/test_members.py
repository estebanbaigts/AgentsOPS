"""/tenant/members and /tenant/transfer-ownership through the HTTP API."""

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.modules.auth import service as auth_service
from agentops_server.security import principal
from tests.conftest import (
    REFRESH_HEADERS,
    FakeClock,
    new_client,
    post_with_cookie,
    register_user,
    wait_for_lock_waiter,
)
from tests.tenants.conftest import (
    MEMBERS,
    TENANT,
    AddMember,
    Member,
    insert_membership,
    login,
    role_of,
)

REFRESH = "/api/v1/auth/refresh"
TRANSFER = "/api/v1/tenant/transfer-ownership"
UNKNOWN = "00000000-0000-7000-8000-000000000000"


async def _audit(admin: AsyncConnection, action: str) -> list[Any]:
    rows = (
        await admin.execute(
            text(
                "SELECT tenant_id, actor_user_id, target_id, details FROM audit_logs "
                "WHERE action = :action ORDER BY created_at, id"
            ),
            {"action": action},
        )
    ).all()
    await admin.rollback()
    return list(rows)


async def _patch(client: AsyncClient, caller: Member, target: str, role: str) -> Response:
    return await client.patch(f"{MEMBERS}/{target}", headers=caller.headers, json={"role": role})


async def test_list_members_paginates_and_needs_admin(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    added = [await add_member(role) for role in ("admin", "member", "viewer")]
    expected = [m.user_id for m in reversed(added)] + [owner.user_id]

    seen: list[dict[str, Any]] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        body = (await client.get(MEMBERS, headers=added[0].headers, params=params)).json()
        seen += body["data"]
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            break
    assert [item["user_id"] for item in seen] == expected
    assert seen[0] == {
        "user_id": added[2].user_id,
        "email": added[2].email,
        "display_name": None,
        "role": "viewer",
        "created_at": seen[0]["created_at"],
    }
    assert seen[-1]["role"] == "owner"

    assert (await client.get(MEMBERS, headers=added[1].headers)).status_code == 403
    bad = await client.get(MEMBERS, headers=owner.headers, params={"cursor": "!!!"})
    assert bad.status_code == 422


async def test_role_change_applies_at_once_and_is_audited(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    member = await add_member("member")
    # Caches the member role for the principal, which the change must drop.
    assert (await client.get(MEMBERS, headers=member.headers)).status_code == 403

    response = await _patch(client, owner, member.user_id, "admin")
    assert response.status_code == 200
    assert response.json()["data"]["role"] == "admin"
    assert response.json()["data"]["email"] == member.email
    assert (await client.get(MEMBERS, headers=member.headers)).status_code == 200

    # The same role again is a no op without an audit row.
    assert (await _patch(client, owner, member.user_id, "admin")).status_code == 200
    [row] = await _audit(admin, "member.role_changed")
    assert str(row.tenant_id) == owner.tenant_id
    assert str(row.actor_user_id) == owner.user_id
    assert row.target_id == member.user_id
    assert row.details == {"from": "member", "to": "admin"}


async def test_unknown_or_foreign_member_is_404(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    other = await register_user(client, email="other@example.com", tenant_name="Other")
    for target in (UNKNOWN, other["user_id"]):
        assert (await _patch(client, owner, target, "viewer")).status_code == 404
        response = await client.delete(f"{MEMBERS}/{target}", headers=owner.headers)
        assert response.status_code == 404
        transfer = await client.post(TRANSFER, headers=owner.headers, json={"user_id": target})
        assert transfer.status_code == 404
    assert (await _patch(client, owner, "not-a-uuid", "viewer")).status_code == 422
    assert (await _patch(client, owner, owner.user_id, "god")).status_code == 422


async def test_the_last_owner_stays(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    for role in ("admin", "member", "viewer"):
        response = await _patch(client, owner, owner.user_id, role)
        assert response.status_code == 409
        assert response.json()["type"].endswith("/last_owner")
    removed = await client.delete(f"{MEMBERS}/{owner.user_id}", headers=owner.headers)
    assert removed.status_code == 409
    assert await role_of(admin, owner.tenant_id, owner.user_id) == "owner"

    second = await add_member("owner")
    assert (await _patch(client, owner, owner.user_id, "admin")).status_code == 200
    removed = await client.delete(f"{MEMBERS}/{second.user_id}", headers=second.headers)
    assert removed.status_code == 409
    # The demoted first owner can no longer touch the remaining owner.
    assert (await _patch(client, owner, second.user_id, "admin")).status_code == 403


async def test_admins_manage_up_to_their_own_role(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    admin_user = await add_member("admin")
    member = await add_member("member")
    assert (await _patch(client, admin_user, member.user_id, "owner")).status_code == 403
    assert (await _patch(client, admin_user, owner.user_id, "admin")).status_code == 403
    response = await client.delete(f"{MEMBERS}/{owner.user_id}", headers=admin_user.headers)
    assert response.status_code == 403
    assert (await _patch(client, admin_user, member.user_id, "viewer")).status_code == 200
    # An admin may demote or remove themselves.
    assert (await _patch(client, admin_user, admin_user.user_id, "member")).status_code == 200
    assert (await client.get(MEMBERS, headers=admin_user.headers)).status_code == 403
    assert await role_of(admin, owner.tenant_id, admin_user.user_id) == "member"


async def test_removal_revokes_this_tenant_only_and_flags_keys(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    clock: FakeClock,
) -> None:
    target = await add_member("admin")
    # The target also owns a tenant of their own, with a live session there.
    home = await register_user(client, email="home@example.com", tenant_name="Home")
    await insert_membership(admin, clock, home["tenant_id"], target.user_id, "member")
    elsewhere = await login(client, target.user_id, target.email, home["tenant_id"])

    target_key = (
        await client.post(
            "/api/v1/api-keys", headers=target.headers, json={"name": "t", "scopes": ["read"]}
        )
    ).json()["data"]
    owner_key = (
        await client.post(
            "/api/v1/api-keys", headers=owner.headers, json={"name": "o", "scopes": ["read"]}
        )
    ).json()["data"]
    clock.advance(5)

    response = await client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
    assert response.status_code == 204
    assert await role_of(admin, owner.tenant_id, target.user_id) is None

    assert (await client.get(TENANT, headers=target.headers)).status_code == 401
    refresh = await post_with_cookie(client, REFRESH, target.refresh_token, REFRESH_HEADERS)
    assert refresh.status_code == 401
    still = await post_with_cookie(client, REFRESH, elsewhere.refresh_token, REFRESH_HEADERS)
    assert still.status_code == 200
    assert (await client.get(TENANT, headers=elsewhere.headers)).status_code == 200

    keys = {
        item["id"]: item["creator_removed_at"]
        for item in (await client.get("/api/v1/api-keys", headers=owner.headers)).json()["data"]
    }
    assert keys[owner_key["id"]] is None
    assert keys[target_key["id"]] is not None

    [row] = await _audit(admin, "member.removed")
    assert row.target_id == target.user_id
    assert row.details == {"role": "admin"}
    assert (
        await client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
    ).status_code == 404


def _pause_first_refresh_after_membership_read(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    entered, release = asyncio.Event(), asyncio.Event()
    original = principal.fetch_membership_state

    async def paused(*args: Any) -> Any:
        state = await original(*args)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return state

    monkeypatch.setattr(auth_service, "fetch_membership_state", paused)
    return entered, release


async def test_removal_revokes_a_refresh_in_flight(
    app: FastAPI,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await add_member("member")
    async with new_client(app) as c1, new_client(app) as c2, new_client(app) as c3:
        entered, release = _pause_first_refresh_after_membership_read(monkeypatch)
        refreshing = asyncio.create_task(
            post_with_cookie(c1, REFRESH, target.refresh_token, REFRESH_HEADERS)
        )
        await entered.wait()
        removing = asyncio.create_task(
            c2.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
        )
        await wait_for_lock_waiter(admin)
        release.set()
        refreshed: Response = await refreshing
        assert (await removing).status_code == 204
        # The refresh read the membership before the removal, so it rotated; its successor dies.
        assert refreshed.status_code == 200
        survivor = refreshed.cookies["agentops_refresh"]
        assert (await post_with_cookie(c3, REFRESH, survivor, REFRESH_HEADERS)).status_code == 401


async def test_concurrent_owner_demotions_keep_an_owner(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    redis: Redis,
) -> None:
    second = await add_member("owner")
    for _ in range(5):
        responses = await asyncio.gather(
            _patch(client, owner, second.user_id, "admin"),
            _patch(client, second, owner.user_id, "admin"),
        )
        assert [r.status_code for r in responses].count(200) == 1
        owners = await admin.scalar(
            text("SELECT count(*) FROM memberships WHERE tenant_id = :t AND role = 'owner'"),
            {"t": owner.tenant_id},
        )
        assert owners == 1
        await admin.execute(
            text("UPDATE memberships SET role = 'owner' WHERE tenant_id = :t"),
            {"t": owner.tenant_id},
        )
        await admin.commit()
        async for key in redis.scan_iter(match=f"{principal.CACHE_PREFIX}*"):
            await redis.delete(key)


async def test_concurrent_owner_removals_keep_an_owner(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    second = await add_member("owner")
    responses = await asyncio.gather(
        client.delete(f"{MEMBERS}/{second.user_id}", headers=owner.headers),
        client.delete(f"{MEMBERS}/{owner.user_id}", headers=second.headers),
    )
    assert [r.status_code for r in responses].count(204) == 1
    owners = await admin.scalar(
        text("SELECT count(*) FROM memberships WHERE tenant_id = :t AND role = 'owner'"),
        {"t": owner.tenant_id},
    )
    assert owners == 1


async def test_transfer_ownership(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    admin_user = await add_member("admin")
    member = await add_member("member")
    response = await client.post(
        TRANSFER, headers=admin_user.headers, json={"user_id": member.user_id}
    )
    assert response.status_code == 403
    response = await client.post(TRANSFER, headers=owner.headers, json={"user_id": owner.user_id})
    assert response.status_code == 422

    response = await client.post(TRANSFER, headers=owner.headers, json={"user_id": member.user_id})
    assert response.status_code == 204
    assert await role_of(admin, owner.tenant_id, member.user_id) == "owner"
    assert await role_of(admin, owner.tenant_id, owner.user_id) == "admin"
    # Both cache entries were dropped: the roles apply on the next request.
    again = await client.post(TRANSFER, headers=owner.headers, json={"user_id": member.user_id})
    assert again.status_code == 403
    assert (await client.get(MEMBERS, headers=member.headers)).status_code == 200

    [row] = await _audit(admin, "tenant.ownership_transferred")
    assert str(row.actor_user_id) == owner.user_id
    assert row.target_id == member.user_id
    assert row.details == {"previous_role": "member"}
