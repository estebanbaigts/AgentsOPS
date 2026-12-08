"""Two tenants built through the API: members, invitations, an API key, an agent, audit rows."""

import os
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
    agent_id: str
    execution_id: str
    trace_id: str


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
    # The same agent name in both tenants: names are unique per tenant only.
    agent = await client.post("/api/v1/agents", headers=owner.headers, json={"name": "shared"})
    assert agent.status_code == 201, agent.text
    execution = await client.post(
        "/api/v1/executions",
        headers=owner.headers,
        json={"agent_id": agent.json()["data"]["id"], "trace_id": os.urandom(16).hex()},
    )
    assert execution.status_code == 201, execution.text
    events = await client.post(
        f"/api/v1/executions/{execution.json()['data']['id']}/events",
        headers=owner.headers,
        json={
            "items": [
                {
                    "span_id": "a1b2c3d4e5f60718",
                    "kind": "custom",
                    "name": "s",
                    "phase": "point",
                    "start_time": "2026-12-03T10:15:00Z",
                }
            ]
        },
    )
    assert events.json() == {"accepted": 1, "rejected": []}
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
        agent_id=agent.json()["data"]["id"],
        execution_id=execution.json()["data"]["id"],
        trace_id=execution.json()["data"]["trace_id"],
    )


@pytest.fixture
async def tenant_a(client: AsyncClient) -> World:
    return await _populate(client, "a")


@pytest.fixture
async def tenant_b(client: AsyncClient, tenant_a: World) -> World:
    return await _populate(client, "b")
