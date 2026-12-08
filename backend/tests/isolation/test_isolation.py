"""Gate 4: tenant A's credentials never reach tenant B's rows, and every tenant table has RLS."""

import json
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import post_with_cookie
from tests.invitations.conftest import ACCEPT, INVITATIONS, invite
from tests.isolation.conftest import World

API = "/api/v1"


async def _ids(client: AsyncClient, path: str, headers: dict[str, str], key: str) -> set[str]:
    response = await client.get(f"{API}/{path}", headers=headers, params={"limit": 200})
    assert response.status_code == 200, response.text
    assert response.json()["meta"]["next_cursor"] is None
    return {item[key] for item in response.json()["data"]}


async def _id_routes(client: AsyncClient, headers: dict[str, str], b: World) -> list[Response]:
    return [
        await client.patch(
            f"{API}/tenant/members/{b.member.user_id}", headers=headers, json={"role": "viewer"}
        ),
        await client.delete(f"{API}/tenant/members/{b.member.user_id}", headers=headers),
        await client.delete(f"{API}/tenant/members/{b.owner.user_id}", headers=headers),
        await client.post(
            f"{API}/tenant/transfer-ownership", headers=headers, json={"user_id": b.owner.user_id}
        ),
        await client.delete(f"{INVITATIONS}/{b.pending_invitation_id}", headers=headers),
        await client.delete(f"{INVITATIONS}/{b.accepted_invitation_id}", headers=headers),
        await client.delete(f"{API}/api-keys/{b.key_id}", headers=headers),
    ]


async def _agent_routes(client: AsyncClient, headers: dict[str, str], b: World) -> list[Response]:
    path = f"{API}/agents/{b.agent_id}"
    return [
        await client.patch(path, headers=headers, json={"name": "taken over"}),
        await client.post(f"{path}/activate", headers=headers),
        await client.post(f"{path}/deactivate", headers=headers),
    ]


async def _b_state(admin: AsyncConnection, b: World) -> Any:
    row = (
        await admin.execute(
            text(
                "SELECT"
                " (SELECT role FROM memberships WHERE tenant_id = :t AND user_id = :m) AS role,"
                " (SELECT revoked_at FROM invitations WHERE id = :i) AS invitation_revoked,"
                " (SELECT revoked_at FROM api_keys WHERE id = :k) AS key_revoked,"
                " (SELECT name || ':' || status FROM agents WHERE id = :a) AS agent"
            ),
            {
                "t": b.tenant_id,
                "m": b.member.user_id,
                "i": b.pending_invitation_id,
                "k": b.key_id,
                "a": b.agent_id,
            },
        )
    ).one()
    await admin.rollback()
    return row


async def test_ids_of_another_tenant_are_404(
    client: AsyncClient, tenant_a: World, tenant_b: World, admin: AsyncConnection
) -> None:
    for response in await _id_routes(client, tenant_a.owner.headers, tenant_b):
        assert response.status_code == 404, response.request.url
    # API keys are refused by these routes before any lookup, so nothing leaks either.
    for response in await _id_routes(client, tenant_a.key_headers, tenant_b):
        assert response.status_code == 403, response.request.url
    agent = f"{API}/agents/{tenant_b.agent_id}"
    for headers in (tenant_a.owner.headers, tenant_a.key_headers):
        assert (await client.get(agent, headers=headers)).status_code == 404
    for response in await _agent_routes(client, tenant_a.owner.headers, tenant_b):
        assert response.status_code == 404, response.request.url
    # The read key may not change agents at all, so it gets 403 before any lookup.
    for response in await _agent_routes(client, tenant_a.key_headers, tenant_b):
        assert response.status_code == 403, response.request.url
    state = await _b_state(admin, tenant_b)
    assert (state.role, state.invitation_revoked, state.key_revoked) == ("member", None, None)
    assert state.agent == "shared:active"


async def test_lists_hold_only_the_callers_rows(
    client: AsyncClient, tenant_a: World, tenant_b: World, admin: AsyncConnection
) -> None:
    a, headers = tenant_a, tenant_a.owner.headers
    assert await _ids(client, "tenant/members", headers, "user_id") == {
        a.owner.user_id,
        a.member.user_id,
    }
    assert await _ids(client, "invitations", headers, "id") == {
        a.accepted_invitation_id,
        a.pending_invitation_id,
    }
    assert await _ids(client, "api-keys", headers, "id") == {a.key_id}
    for caller in (headers, a.key_headers):
        assert await _ids(client, "agents", caller, "id") == {a.agent_id}
        named = await client.get(f"{API}/agents", headers=caller, params={"q": "shared"})
        assert [item["id"] for item in named.json()["data"]] == [a.agent_id]

    rows = (
        await admin.execute(text("SELECT id::text, tenant_id::text AS tenant FROM audit_logs"))
    ).all()
    await admin.rollback()
    own = {row.id for row in rows if row.tenant == a.tenant_id}
    assert {row.tenant for row in rows} >= {a.tenant_id, tenant_b.tenant_id}
    assert await _ids(client, "audit-logs", headers, "id") == own

    me = (await client.get(f"{API}/auth/me", headers=headers)).json()["data"]
    assert [m["tenant_id"] for m in me["memberships"]] == [a.tenant_id]
    member_me = (await client.get(f"{API}/auth/me", headers=a.member.headers)).json()["data"]
    assert {m["tenant_id"] for m in member_me["memberships"]} == {
        a.member.tenant_id,
        a.tenant_id,
    }


async def test_get_tenant_returns_the_callers_tenant(
    client: AsyncClient, tenant_a: World, tenant_b: World
) -> None:
    for headers in (tenant_a.owner.headers, tenant_a.key_headers):
        response = await client.get(f"{API}/tenant", headers=headers)
        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["id"], data["name"]) == (tenant_a.tenant_id, tenant_a.name)


async def test_another_tenants_invitation_token_is_404(
    client: AsyncClient, tenant_a: World, tenant_b: World, admin: AsyncConnection
) -> None:
    response = await client.post(
        ACCEPT, headers=tenant_a.member.headers, json={"token": tenant_b.pending_token}
    )
    assert response.status_code == 404
    assert response.json()["type"].endswith("/invitation_invalid")
    joined = await admin.scalar(
        text("SELECT count(*) FROM memberships WHERE tenant_id = :t AND user_id = :u"),
        {"t": tenant_b.tenant_id, "u": tenant_a.member.user_id},
    )
    await admin.rollback()
    assert joined == 0
    assert (await _b_state(admin, tenant_b)).invitation_revoked is None


async def test_every_tenant_table_forces_rls_with_an_app_policy(admin: AsyncConnection) -> None:
    rows = (
        await admin.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,"
                " (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) AS policies,"
                " (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid"
                "  AND (SELECT oid FROM pg_roles WHERE rolname = 'agentops_app') = ANY(p.polroles)"
                " ) AS app_policies"
                " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND (c.relname = 'tenants'"
                "  OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid"
                "  AND a.attname = 'tenant_id' AND NOT a.attisdropped))"
            )
        )
    ).all()
    await admin.rollback()
    tables = {row.relname: row for row in rows}
    assert {
        "tenants",
        "memberships",
        "api_keys",
        "invitations",
        "audit_logs",
        "agents",
        "tenant_data_keys",
        "executions",
        "spans",
    } <= tables.keys()
    for name, row in tables.items():
        assert row.relrowsecurity, name
        assert row.relforcerowsecurity, name
        if name == "refresh_tokens":
            # The documented exception: forced RLS and no policy, so only the auth role reads it.
            assert row.policies == 0
        else:
            assert row.app_policies >= 1, name
    assert "refresh_tokens" in tables


async def test_audit_details_never_name_another_tenant(
    client: AsyncClient, tenant_a: World, tenant_b: World
) -> None:
    joined = await invite(client, tenant_a.owner, tenant_b.owner.email, "viewer")
    accepted = await client.post(
        ACCEPT, headers=tenant_b.owner.headers, json={"token": joined["token"]}
    )
    assert accepted.status_code == 200
    switched = await post_with_cookie(
        client,
        f"{API}/auth/switch-tenant",
        tenant_b.owner.refresh_token,
        tenant_b.owner.headers,
        json={"tenant_id": tenant_a.tenant_id},
    )
    assert switched.status_code == 200
    response = await client.get(f"{API}/audit-logs", headers=tenant_a.owner.headers)
    assert response.status_code == 200
    items = response.json()["data"]
    assert "auth.tenant.switched" in {item["action"] for item in items}
    assert tenant_b.tenant_id not in json.dumps(items)
