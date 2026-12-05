"""DELETE /tenant: slug confirmation, owner only, and every credential of the tenant dies."""

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import REFRESH_HEADERS, FakeClock, bearer, post_with_cookie, register_user
from tests.tenants.conftest import TENANT, AddMember, Member, insert_membership, login

REFRESH = "/api/v1/auth/refresh"


async def _slug(client: AsyncClient, owner: Member) -> str:
    slug: str = (await client.get(TENANT, headers=owner.headers)).json()["data"]["slug"]
    return slug


async def test_delete_needs_the_owner_and_the_slug(
    client: AsyncClient, owner: Member, add_member: AddMember, admin: AsyncConnection
) -> None:
    slug = await _slug(client, owner)
    admin_user = await add_member("admin")
    refused = await client.request(
        "DELETE", TENANT, headers=admin_user.headers, json={"slug": slug}
    )
    assert refused.status_code == 403
    for body in ({"slug": "acme"}, {"slug": slug.upper()}):
        response = await client.request("DELETE", TENANT, headers=owner.headers, json=body)
        assert response.status_code == 422
        assert response.json()["type"].endswith("/slug_mismatch")
    for body in ({}, {"slug": "x" * 64}, {"slug": "a\u0000"}):
        response = await client.request("DELETE", TENANT, headers=owner.headers, json=body)
        assert response.status_code == 422
    deleted_at = await admin.scalar(
        text("SELECT deleted_at FROM tenants WHERE id = :t"), {"t": owner.tenant_id}
    )
    assert deleted_at is None


async def test_delete_kills_every_credential_of_the_tenant(
    client: AsyncClient,
    owner: Member,
    add_member: AddMember,
    admin: AsyncConnection,
    clock: FakeClock,
) -> None:
    slug = await _slug(client, owner)
    member = await add_member("member")
    key = (
        await client.post(
            "/api/v1/api-keys", headers=owner.headers, json={"name": "k", "scopes": ["read"]}
        )
    ).json()["data"]["key"]
    # The owner also belongs to another tenant, which must survive.
    other = await register_user(client, email="other@example.com", tenant_name="Other")
    await insert_membership(admin, clock, other["tenant_id"], owner.user_id, "viewer")
    elsewhere = await login(client, owner.user_id, owner.email, other["tenant_id"])
    assert (await client.get(TENANT, headers=bearer(key))).status_code == 200

    response = await client.request("DELETE", TENANT, headers=owner.headers, json={"slug": slug})
    assert response.status_code == 202

    for headers in (owner.headers, member.headers, bearer(key)):
        assert (await client.get(TENANT, headers=headers)).status_code == 401
    for token in (owner.refresh_token, member.refresh_token):
        refreshed = await post_with_cookie(client, REFRESH, token, REFRESH_HEADERS)
        assert refreshed.status_code == 401
    live = await admin.scalar(
        text("SELECT count(*) FROM refresh_tokens WHERE tenant_id = :t AND revoked_at IS NULL"),
        {"t": owner.tenant_id},
    )
    assert live == 0

    assert (await client.get(TENANT, headers=elsewhere.headers)).status_code == 200
    still = await post_with_cookie(client, REFRESH, elsewhere.refresh_token, REFRESH_HEADERS)
    assert still.status_code == 200

    audit = (
        await admin.execute(
            text("SELECT tenant_id, actor_user_id FROM audit_logs WHERE action = 'tenant.deleted'")
        )
    ).one()
    assert (str(audit.tenant_id), str(audit.actor_user_id)) == (owner.tenant_id, owner.user_id)


async def test_delete_twice_is_409(
    client: AsyncClient, owner: Member, admin: AsyncConnection
) -> None:
    # The GET caches the live principal, so the request passes authentication for a few seconds.
    slug = await _slug(client, owner)
    await admin.execute(
        text("UPDATE tenants SET deleted_at = now() WHERE id = :t"), {"t": owner.tenant_id}
    )
    await admin.commit()
    response = await client.request("DELETE", TENANT, headers=owner.headers, json={"slug": slug})
    assert response.status_code == 409
    assert response.json()["type"].endswith("/tenant_deleted")
