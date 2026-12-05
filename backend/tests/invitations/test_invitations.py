"""/invitations through the HTTP API: create, list, revoke and accept, failure paths included."""

import asyncio
import hashlib
import io
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agentops_server.core.config import Settings
from agentops_server.core.logging import configure_logging
from agentops_server.main import create_app
from tests.conftest import (
    DOWN_REDIS_URL,
    FakeClock,
    bearer,
    new_client,
    register_user,
    wait_for_lock_waiter,
)
from tests.invitations.conftest import ACCEPT, INVITATIONS, invite, register
from tests.tenants.conftest import TENANT, AddMember, Member, login

SEVEN_DAYS = 7 * 24 * 3600
UNKNOWN = "00000000-0000-7000-8000-000000000000"


async def _accept(client: AsyncClient, user: Member, token: str) -> Response:
    return await client.post(ACCEPT, headers=user.headers, json={"token": token})


async def _listed(client: AsyncClient, caller: Member) -> list[dict[str, Any]]:
    response = await client.get(INVITATIONS, headers=caller.headers)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["data"]
    return items


async def _scalar(admin: AsyncConnection, sql: str, **params: Any) -> Any:
    value = await admin.scalar(text(sql), params)
    await admin.rollback()
    return value


async def test_create_has_one_shape_and_shows_the_token_once(
    client: AsyncClient, owner: Member, admin: AsyncConnection, clock: FakeClock
) -> None:
    await register(client, "known@example.com")
    known = await invite(client, owner, "  Known@Example.com ", "member")
    unknown = await invite(client, owner, "nobody@example.com", "viewer")

    assert set(known) == set(unknown) == {"id", "email", "role", "expires_at", "token"}
    assert known["email"] == "known@example.com"
    assert datetime.fromisoformat(known["expires_at"]) == clock.now + timedelta(days=7)
    stored = await _scalar(
        admin, "SELECT token_hash FROM invitations WHERE id = :id", id=known["id"]
    )
    assert bytes(stored) == hashlib.sha256(known["token"].encode()).digest()

    listing = await client.get(INVITATIONS, headers=owner.headers)
    for token in (known["token"], unknown["token"]):
        assert token not in listing.text
    items = listing.json()["data"]
    assert [item["id"] for item in items] == [unknown["id"], known["id"]]
    assert items[1] == {
        "id": known["id"],
        "email": "known@example.com",
        "role": "member",
        "status": "pending",
        "invited_by": owner.user_id,
        "created_at": items[1]["created_at"],
        "expires_at": known["expires_at"],
    }

    audit = (
        await admin.execute(
            text(
                "SELECT actor_user_id, target_id, details, details::text AS raw FROM audit_logs "
                "WHERE action = 'invitation.created' ORDER BY target_id"
            )
        )
    ).all()
    await admin.rollback()
    assert [row.target_id for row in audit] == sorted([known["id"], unknown["id"]])
    assert {str(row.actor_user_id) for row in audit} == {owner.user_id}
    assert sorted(row.details["role"] for row in audit) == ["member", "viewer"]
    assert not any(known["token"] in row.raw or unknown["token"] in row.raw for row in audit)


async def test_reinvite_revokes_the_pending_invitation(
    client: AsyncClient, owner: Member, clock: FakeClock
) -> None:
    first = await invite(client, owner, "x@example.com", "member")
    clock.advance(1)
    second = await invite(client, owner, "x@example.com", "viewer")
    statuses = {item["id"]: item["status"] for item in await _listed(client, owner)}
    assert statuses == {first["id"]: "revoked", second["id"]: "pending"}

    invitee = await register(client, "x@example.com")
    assert (await _accept(client, invitee, first["token"])).status_code == 404
    accepted = await _accept(client, invitee, second["token"])
    assert accepted.json()["data"] == {"tenant_id": owner.tenant_id, "role": "viewer"}


async def test_reinvite_after_expiry_revokes_the_expired_one(
    client: AsyncClient, owner: Member, clock: FakeClock
) -> None:
    first = await invite(client, owner, "late@example.com")
    clock.advance(SEVEN_DAYS + 60)
    owner = await login(client, owner.user_id, owner.email, owner.tenant_id)
    assert (await _listed(client, owner))[0]["status"] == "expired"
    second = await invite(client, owner, "late@example.com")
    statuses = {item["id"]: item["status"] for item in await _listed(client, owner)}
    assert statuses == {first["id"]: "revoked", second["id"]: "pending"}


async def test_members_cannot_be_invited_again(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    member = await add_member("viewer")
    for email in (owner.email, member.email.upper()):
        response = await client.post(
            INVITATIONS, headers=owner.headers, json={"email": email, "role": "member"}
        )
        assert response.status_code == 409
        assert response.json()["type"].endswith("/already_member")
    assert await _listed(client, owner) == []


async def test_who_may_invite_which_role(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    admin_user = await add_member("admin")
    for role in ("admin", "member", "viewer"):
        await invite(client, admin_user, f"{role}@example.com", role)
    for caller in (await add_member("member"), await add_member("viewer")):
        response = await client.post(
            INVITATIONS, headers=caller.headers, json={"email": "a@example.com", "role": "viewer"}
        )
        assert response.status_code == 403
        assert (await client.get(INVITATIONS, headers=caller.headers)).status_code == 403
        deleted = await client.delete(f"{INVITATIONS}/{UNKNOWN}", headers=caller.headers)
        assert deleted.status_code == 403
    key = (
        await client.post(
            "/api/v1/api-keys", headers=owner.headers, json={"name": "k", "scopes": ["read"]}
        )
    ).json()["data"]["key"]
    refused = await client.post(
        INVITATIONS, headers=bearer(key), json={"email": "b@example.com", "role": "viewer"}
    )
    assert refused.status_code == 403
    assert (await client.post(ACCEPT, headers=bearer(key), json={"token": "t"})).status_code == 403

    for body in (
        {"email": "c@example.com", "role": "owner"},
        {"email": "c@example.com", "role": "god"},
        {"email": "not an email", "role": "viewer"},
        {"email": "c@example.com"},
        {"email": "c\u0000@example.com", "role": "viewer"},
    ):
        response = await client.post(INVITATIONS, headers=owner.headers, json=body)
        assert response.status_code == 422, body


async def test_accept_then_switch_tenant(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    invitation = await invite(client, owner, "invitee@example.com", "admin")
    invitee = await register(client, "invitee@example.com")

    accepted = await _accept(client, invitee, invitation["token"])
    assert accepted.status_code == 200
    assert accepted.json() == {"data": {"tenant_id": owner.tenant_id, "role": "admin"}}
    again = await _accept(client, invitee, invitation["token"])
    assert again.status_code == 404

    switched = await client.post(
        "/api/v1/auth/switch-tenant", headers=invitee.headers, json={"tenant_id": owner.tenant_id}
    )
    assert switched.status_code == 200
    headers = bearer(switched.json()["data"]["access_token"])
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()["data"]
    assert (me["tenant"]["id"], me["role"]) == (owner.tenant_id, "admin")
    assert {m["tenant_id"] for m in me["memberships"]} == {owner.tenant_id, invitee.tenant_id}
    assert (await client.get(INVITATIONS, headers=headers)).status_code == 200

    [item] = await _listed(client, owner)
    assert item["status"] == "accepted"
    row = (
        await admin.execute(
            text(
                "SELECT i.accepted_by, a.tenant_id, a.actor_user_id, a.target_id, a.details "
                "FROM invitations i JOIN audit_logs a ON a.target_id = i.id::text "
                "WHERE a.action = 'invitation.accepted'"
            )
        )
    ).one()
    await admin.rollback()
    assert str(row.accepted_by) == invitee.user_id
    assert str(row.tenant_id) == owner.tenant_id
    assert str(row.actor_user_id) == invitee.user_id
    assert row.target_id == invitation["id"]
    assert row.details == {"role": "admin"}


async def test_every_invalid_invitation_gets_the_same_404(
    client: AsyncClient, owner: Member, clock: FakeClock
) -> None:
    revoked = await invite(client, owner, "revoked@example.com")
    assert (
        await client.delete(f"{INVITATIONS}/{revoked['id']}", headers=owner.headers)
    ).status_code == 204
    accepted = await invite(client, owner, "accepted@example.com")
    someone_else = await invite(client, owner, "target@example.com")
    expiring = await invite(client, owner, "expired@example.com")

    gone_owner = await register(client, "gone@example.com")
    in_deleted = await invite(client, gone_owner, "deleted@example.com")
    slug = (await client.get(TENANT, headers=gone_owner.headers)).json()["data"]["slug"]
    deleted = await client.request(
        "DELETE", TENANT, headers=gone_owner.headers, json={"slug": slug}
    )
    assert deleted.status_code == 202

    accepter = await register(client, "accepted@example.com")
    assert (await _accept(client, accepter, accepted["token"])).status_code == 200
    cases = [
        (await register(client, "unknown@example.com"), "no such token"),
        (await register(client, "revoked@example.com"), revoked["token"]),
        (accepter, accepted["token"]),
        (await register(client, "mismatch@example.com"), someone_else["token"]),
        (await register(client, "deleted@example.com"), in_deleted["token"]),
    ]
    expired_user = await register(client, "expired@example.com")
    responses = [await _accept(client, user, token) for user, token in cases]
    clock.advance(SEVEN_DAYS)
    expired_user = await login(
        client, expired_user.user_id, expired_user.email, expired_user.tenant_id
    )
    responses.append(await _accept(client, expired_user, expiring["token"]))

    bodies = {r.content.replace(r.json()["request_id"].encode(), b"") for r in responses}
    assert len(bodies) == 1
    assert {r.status_code for r in responses} == {404}
    assert responses[0].json()["type"].endswith("/invitation_invalid")


async def test_invitations_expire_after_seven_days(
    client: AsyncClient, owner: Member, clock: FakeClock
) -> None:
    early = await invite(client, owner, "early@example.com")
    late = await invite(client, owner, "late@example.com")
    users = [await register(client, email) for email in ("early@example.com", "late@example.com")]
    clock.advance(SEVEN_DAYS - 1)
    early_user, late_user = [await login(client, u.user_id, u.email, u.tenant_id) for u in users]
    assert (await _accept(client, early_user, early["token"])).status_code == 200
    clock.advance(1)
    late_user = await login(client, late_user.user_id, late_user.email, late_user.tenant_id)
    assert (await _accept(client, late_user, late["token"])).status_code == 404
    owner = await login(client, owner.user_id, owner.email, owner.tenant_id)
    statuses = {item["email"]: item["status"] for item in await _listed(client, owner)}
    assert statuses == {"early@example.com": "accepted", "late@example.com": "expired"}


async def test_concurrent_accepts_create_one_membership(
    app: FastAPI,
    client: AsyncClient,
    owner: Member,
    admin: AsyncConnection,
    migrator_engine: AsyncEngine,
) -> None:
    invitation = await invite(client, owner, "twice@example.com")
    invitee = await register(client, "twice@example.com")
    async with new_client(app) as c1, new_client(app) as c2, migrator_engine.connect() as blocker:
        # The tenant row lock stalls the membership insert, so both accepts overlap.
        await blocker.execute(
            text("SELECT id FROM tenants WHERE id = :t FOR UPDATE"), {"t": owner.tenant_id}
        )
        tasks = [asyncio.create_task(_accept(c, invitee, invitation["token"])) for c in (c1, c2)]
        await wait_for_lock_waiter(admin, count=2)
        await blocker.rollback()
        responses = await asyncio.gather(*tasks)
    assert sorted(r.status_code for r in responses) == [200, 404]
    count = await _scalar(
        admin,
        "SELECT count(*) FROM memberships WHERE tenant_id = :t AND user_id = :u",
        t=owner.tenant_id,
        u=invitee.user_id,
    )
    assert count == 1
    audits = await _scalar(
        admin, "SELECT count(*) FROM audit_logs WHERE action = 'invitation.accepted'"
    )
    assert audits == 1


async def test_already_member_accepting_gets_409(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    invitation = await invite(client, owner, "member@example.com")
    # A membership created another way after the invitation, as the migrator can.
    member = await add_member("viewer", email="member@example.com")
    response = await _accept(client, member, invitation["token"])
    assert response.status_code == 409
    assert response.json()["type"].endswith("/already_member")
    accepted_at = await _scalar(
        admin, "SELECT accepted_at FROM invitations WHERE id = :id", id=invitation["id"]
    )
    assert accepted_at is None


async def test_revoke_rules(client: AsyncClient, owner: Member, admin: AsyncConnection) -> None:
    pending = await invite(client, owner, "pending@example.com")
    for _ in range(2):
        response = await client.delete(f"{INVITATIONS}/{pending['id']}", headers=owner.headers)
        assert response.status_code == 204
    audits = await _scalar(
        admin,
        "SELECT count(*) FROM audit_logs WHERE action = 'invitation.revoked' AND target_id = :id",
        id=pending["id"],
    )
    assert audits == 1

    accepted = await invite(client, owner, "accepted@example.com")
    invitee = await register(client, "accepted@example.com")
    assert (await _accept(client, invitee, accepted["token"])).status_code == 200
    conflict = await client.delete(f"{INVITATIONS}/{accepted['id']}", headers=owner.headers)
    assert conflict.status_code == 409
    assert conflict.json()["type"].endswith("/invitation_accepted")

    other = await register(client, "other@example.com")
    foreign = await invite(client, other, "foreign@example.com")
    for target in (UNKNOWN, foreign["id"]):
        response = await client.delete(f"{INVITATIONS}/{target}", headers=owner.headers)
        assert response.status_code == 404
    assert (await _listed(client, other))[0]["status"] == "pending"
    bad = await client.delete(f"{INVITATIONS}/not-a-uuid", headers=owner.headers)
    assert bad.status_code == 422


async def test_list_paginates(client: AsyncClient, owner: Member, clock: FakeClock) -> None:
    created = []
    for index in range(3):
        created.append((await invite(client, owner, f"p{index}@example.com"))["id"])
        clock.advance(1)
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        body = (await client.get(INVITATIONS, headers=owner.headers, params=params)).json()
        seen += [item["id"] for item in body["data"]]
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            break
    assert seen == created[::-1]
    bad = await client.get(INVITATIONS, headers=owner.headers, params={"cursor": "!!!"})
    assert bad.status_code == 422


async def test_invitations_are_limited_per_tenant(
    client: AsyncClient, owner: Member, clock: FakeClock
) -> None:
    for index in range(100):
        await invite(client, owner, f"bulk{index}@example.com")
    limited = await client.post(
        INVITATIONS, headers=owner.headers, json={"email": "one@example.com", "role": "viewer"}
    )
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    # Another tenant has its own bucket.
    other = await register(client, "other@example.com")
    await invite(client, other, "one@example.com")

    clock.advance(3600)
    owner = await login(client, owner.user_id, owner.email, owner.tenant_id)
    await invite(client, owner, "one@example.com")


async def test_accepts_are_limited_per_user(client: AsyncClient, owner: Member) -> None:
    invitee = await register(client, "guesser@example.com")
    for index in range(10):
        assert (await _accept(client, invitee, f"guess-{index}")).status_code == 404
    invitation = await invite(client, owner, "guesser@example.com")
    limited = await _accept(client, invitee, invitation["token"])
    assert limited.status_code == 429
    other = await register(client, "other@example.com")
    assert (await _accept(client, other, "guess")).status_code == 404


async def test_invitation_buckets_fail_closed_without_redis(
    client: AsyncClient, owner: Member, test_settings: Settings, clock: FakeClock
) -> None:
    invitee = await register(client, "invitee@example.com")
    down = create_app(test_settings.model_copy(update={"redis_url": DOWN_REDIS_URL}), clock=clock)
    async with AsyncClient(transport=ASGITransport(app=down), base_url="https://testserver") as ac:
        created = await ac.post(
            INVITATIONS, headers=owner.headers, json={"email": "x@example.com", "role": "viewer"}
        )
        accepted = await _accept(ac, invitee, "some token")
    await down.state.redis.aclose()
    await down.state.db.dispose()
    for response in (created, accepted):
        assert response.status_code == 503
        assert response.json()["type"].endswith("/rate_limiter_unavailable")


@pytest.fixture
def log_stream(app: FastAPI) -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    yield stream
    configure_logging("INFO")


async def test_logs_hold_no_invitation_token(
    client: AsyncClient, owner: Member, log_stream: io.StringIO
) -> None:
    invitation = await invite(client, owner, "logged@example.com")
    revoked = await invite(client, owner, "revoked@example.com")
    await client.delete(f"{INVITATIONS}/{revoked['id']}", headers=owner.headers)
    invitee = await register_user(client, email="logged@example.com", tenant_name="Home")
    headers = bearer(invitee["access_token"])
    for token in (invitation["token"], revoked["token"], invitation["token"]):
        await client.post(ACCEPT, headers=headers, json={"token": token})
    await client.get(INVITATIONS, headers=owner.headers)

    logs = log_stream.getvalue()
    assert "invitations" in logs
    for token in (invitation["token"], revoked["token"]):
        assert token not in logs
        assert hashlib.sha256(token.encode()).hexdigest() not in logs


async def test_removing_the_inviter_revokes_their_pending_invitations(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    inviter = await add_member("admin", email="rogue@example.com")
    token = (await invite(client, inviter, "rogue.alt@example.com", "admin"))["token"]
    removed = await client.delete(f"{TENANT}/members/{inviter.user_id}", headers=owner.headers)
    assert removed.status_code == 204
    alt = await register(client, "rogue.alt@example.com")
    response = await _accept(client, alt, token)
    assert response.status_code == 404
    assert response.json()["type"].endswith("/invitation_invalid")
    assert [i["status"] for i in await _listed(client, owner)] == ["revoked"]
    revoked = await _scalar(
        admin,
        "SELECT count(*) FROM audit_logs "
        "WHERE action = 'invitation.revoked' AND actor_user_id = :o",
        o=owner.user_id,
    )
    assert revoked == 1


async def test_demoting_the_inviter_revokes_invitations_above_the_new_role(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    inviter = await add_member("admin", email="rogue@example.com")
    as_admin = (await invite(client, inviter, "alt.admin@example.com", "admin"))["token"]
    as_member = (await invite(client, inviter, "alt.member@example.com", "member"))["token"]
    demoted = await client.patch(
        f"{TENANT}/members/{inviter.user_id}", headers=owner.headers, json={"role": "member"}
    )
    assert demoted.status_code == 200
    refused = await _accept(client, await register(client, "alt.admin@example.com"), as_admin)
    assert refused.status_code == 404
    assert refused.json()["type"].endswith("/invitation_invalid")
    kept = await _accept(client, await register(client, "alt.member@example.com"), as_member)
    assert kept.status_code == 200
    assert kept.json()["data"]["role"] == "member"
