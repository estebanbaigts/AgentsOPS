"""GET /audit-logs: admins read their tenant's rows, newest first, with an action filter."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import FakeClock, bearer, register_user
from tests.tenants.conftest import MEMBERS, AddMember, Member

AUDIT_LOGS = "/api/v1/audit-logs"


async def _pages(client: AsyncClient, caller: Member, **params: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = params | ({"cursor": cursor} if cursor else {})
        response = await client.get(AUDIT_LOGS, headers=caller.headers, params=query)
        assert response.status_code == 200, response.text
        seen += response.json()["data"]
        cursor = response.json()["meta"]["next_cursor"]
        if cursor is None:
            return seen


async def test_admins_page_through_their_tenant_newest_first(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    clock: FakeClock,
) -> None:
    admin_user = await add_member("admin")
    member = await add_member("member")
    for role in ("viewer", "member"):
        clock.advance(1)
        patched = await client.patch(
            f"{MEMBERS}/{member.user_id}",
            headers={**owner.headers, "User-Agent": "audit-test"},
            json={"role": role},
        )
        assert patched.status_code == 200
    await register_user(client, email="other@example.com", tenant_name="Other")

    items = await _pages(client, admin_user, limit=2)
    expected = (
        await admin.scalars(
            text(
                "SELECT id::text FROM audit_logs WHERE tenant_id = :t "
                "ORDER BY created_at DESC, id DESC"
            ),
            {"t": owner.tenant_id},
        )
    ).all()
    await admin.rollback()
    assert [item["id"] for item in items] == list(expected)
    assert items[0] == {
        "id": items[0]["id"],
        "action": "member.role_changed",
        "actor_user_id": owner.user_id,
        "actor_api_key_id": None,
        "target_type": "user",
        "target_id": member.user_id,
        "ip": "127.0.0.1",
        "user_agent": "audit-test",
        "details": {"from": "viewer", "to": "member"},
        "created_at": items[0]["created_at"],
    }

    filtered = await _pages(client, owner, action="member.role_changed")
    assert [item["details"]["to"] for item in filtered] == ["member", "viewer"]
    assert await _pages(client, owner, action="member.role") == []


async def test_audit_logs_need_an_admin_user_and_valid_parameters(
    client: AsyncClient, owner: Member, add_member: AddMember
) -> None:
    for role in ("member", "viewer"):
        caller = await add_member(role)
        assert (await client.get(AUDIT_LOGS, headers=caller.headers)).status_code == 403
    key = (
        await client.post(
            "/api/v1/api-keys", headers=owner.headers, json={"name": "k", "scopes": ["read"]}
        )
    ).json()["data"]["key"]
    assert (await client.get(AUDIT_LOGS, headers=bearer(key))).status_code == 403
    assert (await client.get(AUDIT_LOGS)).status_code == 401
    for params in ({"action": "a" * 101}, {"action": "a\u0001"}, {"cursor": "!!!"}, {"limit": 0}):
        response = await client.get(AUDIT_LOGS, headers=owner.headers, params=params)
        assert response.status_code == 422, params
