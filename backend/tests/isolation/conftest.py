"""Two tenants built through the API, each with members, invitations, an API key and audit rows."""

from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import bearer, register_user
from tests.invitations.conftest import ACCEPT, invite
from tests.tenants.conftest import Member


@dataclass(frozen=True)
class World:
    tenant_id: str
    name: str
    owner: Member
    member: Member
    accepted_invitation_id: str
    pending_invitation_id: str
    pending_token: str
    key_id: str
    key_headers: dict[str, str]


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


async def _user(client: AsyncClient, email: str, tenant_name: str) -> Member:
    registered = await register_user(client, email=email, tenant_name=tenant_name)
    return Member(
        user_id=registered["user_id"],
        email=email,
        tenant_id=registered["tenant_id"],
        headers=bearer(registered["access_token"]),
        refresh_token=registered["refresh_token"],
    )


async def _populate(client: AsyncClient, label: str) -> World:
    owner = await _user(client, f"owner-{label}@example.com", f"Tenant {label}")
    member = await _user(client, f"member-{label}@example.com", f"Home {label}")
    accepted = await invite(client, owner, member.email, "member")
    response = await client.post(ACCEPT, headers=member.headers, json={"token": accepted["token"]})
    assert response.status_code == 200, response.text
    pending = await invite(client, owner, f"pending-{label}@example.com", "viewer")
    key = await client.post(
        "/api/v1/api-keys", headers=owner.headers, json={"name": label, "scopes": ["read"]}
    )
    assert key.status_code == 201, key.text
    return World(
        tenant_id=owner.tenant_id,
        name=f"Tenant {label}",
        owner=owner,
        member=member,
        accepted_invitation_id=accepted["id"],
        pending_invitation_id=pending["id"],
        pending_token=pending["token"],
        key_id=key.json()["data"]["id"],
        key_headers=bearer(key.json()["data"]["key"]),
    )


@pytest.fixture
async def tenant_a(client: AsyncClient) -> World:
    return await _populate(client, "a")


@pytest.fixture
async def tenant_b(client: AsyncClient, tenant_a: World) -> World:
    return await _populate(client, "b")
