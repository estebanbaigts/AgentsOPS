"""Reuses the owner and member fixtures of tests/tenants; invitees register through the API."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import bearer, register_user
from tests.tenants.conftest import Member, add_member, owner  # noqa: F401

INVITATIONS = "/api/v1/invitations"
ACCEPT = "/api/v1/invitations/accept"


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


async def invite(
    client: AsyncClient, inviter: Member, email: str, role: str = "member"
) -> dict[str, Any]:
    response = await client.post(
        INVITATIONS, headers=inviter.headers, json={"email": email, "role": role}
    )
    assert response.status_code == 202, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def register(client: AsyncClient, email: str) -> Member:
    """A user with an account and a tenant of their own, who has not accepted anything yet."""
    registered = await register_user(client, email=email, tenant_name="Home")
    return Member(
        user_id=registered["user_id"],
        email=email,
        tenant_id=registered["tenant_id"],
        headers=bearer(registered["access_token"]),
        refresh_token=registered["refresh_token"],
    )
