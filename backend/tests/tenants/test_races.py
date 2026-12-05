"""Requests racing a removal, a demotion or a tenant deletion lose, through the HTTP API."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agentops_server.security import principal
from tests.conftest import FakeClock, new_client, register_user, wait_for_lock_waiter
from tests.tenants.conftest import (
    MEMBERS,
    TENANT,
    AddMember,
    Member,
    insert_membership,
    login,
    role_of,
)

INVITATIONS = "/api/v1/invitations"


def _pause_after_membership_read(
    monkeypatch: pytest.MonkeyPatch, user: Member
) -> tuple[asyncio.Event, asyncio.Event]:
    """Holds the member's next lookup in their tenant between its database read and cache write."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = principal.fetch_membership_state

    async def paused(session: Any, uid: Any, tid: Any) -> Any:
        state = await original(session, uid, tid)
        if (str(uid), str(tid)) == (user.user_id, user.tenant_id) and not release.is_set():
            entered.set()
            await release.wait()
        return state

    monkeypatch.setattr(principal, "fetch_membership_state", paused)
    return entered, release


async def _stale_lookup_during(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, user: Member, change: Any
) -> None:
    """Runs change while a request of user holds the state it read before the change."""
    entered, release = _pause_after_membership_read(monkeypatch, user)
    async with new_client(app) as other:
        inflight = asyncio.create_task(other.get(TENANT, headers=user.headers))
        await entered.wait()
        await change()
        release.set()
        await inflight


async def test_removed_member_is_not_cached_back(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await add_member("admin")

    async def remove() -> None:
        response = await client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
        assert response.status_code == 204

    await _stale_lookup_during(app, monkeypatch, target, remove)
    assert (await client.get(MEMBERS, headers=target.headers)).status_code == 401
    invited = await client.post(
        INVITATIONS, headers=target.headers, json={"email": target.email, "role": "admin"}
    )
    assert invited.status_code == 401


async def test_demoted_admin_is_not_cached_back(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await add_member("admin")

    async def demote() -> None:
        response = await client.patch(
            f"{MEMBERS}/{target.user_id}", headers=owner.headers, json={"role": "viewer"}
        )
        assert response.status_code == 200

    await _stale_lookup_during(app, monkeypatch, target, demote)
    assert (await client.get(MEMBERS, headers=target.headers)).status_code == 403
    invited = await client.post(
        INVITATIONS, headers=target.headers, json={"email": "alt@example.com", "role": "admin"}
    )
    assert invited.status_code == 403


async def test_logout_all_keeps_the_removal_marker(
    *,
    app: FastAPI,
    client: AsyncClient,
    admin: AsyncConnection,
    clock: FakeClock,
    owner: Member,
    add_member: AddMember,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await add_member("admin")
    other = await register_user(client, "other@example.com", "Other")
    await insert_membership(admin, clock, other["tenant_id"], target.user_id, "member")
    elsewhere = await login(client, target.user_id, target.email, other["tenant_id"])

    async def remove_then_logout_all_elsewhere() -> None:
        response = await client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
        assert response.status_code == 204
        response = await client.post("/api/v1/auth/logout-all", headers=elsewhere.headers)
        assert response.status_code == 204

    await _stale_lookup_during(app, monkeypatch, target, remove_then_logout_all_elsewhere)
    assert (await client.get(MEMBERS, headers=target.headers)).status_code == 401


async def test_deleted_tenant_is_not_cached_back(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = await add_member("member")
    slug = (await client.get(TENANT, headers=owner.headers)).json()["data"]["slug"]

    async def delete() -> None:
        response = await client.request(
            "DELETE", TENANT, headers=owner.headers, json={"slug": slug}
        )
        assert response.status_code == 202

    await _stale_lookup_during(app, monkeypatch, member, delete)
    assert (await client.get(TENANT, headers=member.headers)).status_code == 401


@pytest.fixture
async def tenant_lock(migrator_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Taken with lock_tenant once the members exist, so later requests queue in send order."""
    conn = await migrator_engine.connect()
    yield conn
    await conn.close()


async def lock_tenant(conn: AsyncConnection, tenant_id: str) -> None:
    await conn.execute(text("SELECT id FROM tenants WHERE id = :t FOR UPDATE"), {"t": tenant_id})


async def test_owner_removed_while_waiting_cannot_delete_the_tenant(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    tenant_lock: AsyncConnection,
) -> None:
    second = await add_member("owner")
    slug = (await client.get(TENANT, headers=owner.headers)).json()["data"]["slug"]
    await lock_tenant(tenant_lock, owner.tenant_id)
    removing = asyncio.create_task(
        client.delete(f"{MEMBERS}/{owner.user_id}", headers=second.headers)
    )
    await wait_for_lock_waiter(admin, 1)
    deleting = asyncio.create_task(
        client.request("DELETE", TENANT, headers=owner.headers, json={"slug": slug})
    )
    await wait_for_lock_waiter(admin, 2)
    await tenant_lock.rollback()
    assert (await removing).status_code == 204
    assert (await deleting).status_code == 403
    deleted_at = await admin.scalar(
        text("SELECT deleted_at FROM tenants WHERE id = :t"), {"t": owner.tenant_id}
    )
    await admin.rollback()
    assert deleted_at is None


async def test_owner_demoted_while_waiting_cannot_change_owner_settings(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    tenant_lock: AsyncConnection,
) -> None:
    second = await add_member("owner")
    await lock_tenant(tenant_lock, owner.tenant_id)
    demoting = asyncio.create_task(
        client.patch(f"{MEMBERS}/{owner.user_id}", headers=second.headers, json={"role": "admin"})
    )
    await wait_for_lock_waiter(admin, 1)
    patching = asyncio.create_task(
        client.patch(TENANT, headers=owner.headers, json={"quotas": {"max_concurrent_runs": 7}})
    )
    await wait_for_lock_waiter(admin, 2)
    await tenant_lock.rollback()
    assert (await demoting).status_code == 200
    assert (await patching).status_code == 403
    assert await role_of(admin, owner.tenant_id, owner.user_id) == "admin"
    quotas = await admin.scalar(
        text("SELECT quotas FROM tenants WHERE id = :t"), {"t": owner.tenant_id}
    )
    await admin.rollback()
    assert quotas.get("max_concurrent_runs") != 7


async def test_admin_removed_while_waiting_cannot_change_settings(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    tenant_lock: AsyncConnection,
) -> None:
    target = await add_member("admin")
    await lock_tenant(tenant_lock, owner.tenant_id)
    removing = asyncio.create_task(
        client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
    )
    await wait_for_lock_waiter(admin, 1)
    patching = asyncio.create_task(
        client.patch(TENANT, headers=target.headers, json={"name": "Taken"})
    )
    await wait_for_lock_waiter(admin, 2)
    await tenant_lock.rollback()
    assert (await removing).status_code == 204
    assert (await patching).status_code == 403
    name = await admin.scalar(
        text("SELECT name FROM tenants WHERE id = :t"), {"t": owner.tenant_id}
    )
    await admin.rollback()
    assert name == "Acme"


async def test_admin_removed_while_waiting_cannot_invite(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    tenant_lock: AsyncConnection,
) -> None:
    target = await add_member("admin")
    await lock_tenant(tenant_lock, owner.tenant_id)
    removing = asyncio.create_task(
        client.delete(f"{MEMBERS}/{target.user_id}", headers=owner.headers)
    )
    await wait_for_lock_waiter(admin, 1)
    inviting = asyncio.create_task(
        client.post(
            INVITATIONS, headers=target.headers, json={"email": "alt@example.com", "role": "admin"}
        )
    )
    await wait_for_lock_waiter(admin, 2)
    await tenant_lock.rollback()
    assert (await removing).status_code == 204
    assert (await inviting).status_code == 403
    pending = await admin.scalar(
        text("SELECT count(*) FROM invitations WHERE revoked_at IS NULL AND accepted_at IS NULL")
    )
    await admin.rollback()
    assert pending == 0
