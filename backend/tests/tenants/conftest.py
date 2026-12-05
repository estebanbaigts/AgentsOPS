"""A registered owner and a helper that adds members of any role to the owner's tenant.

Members are inserted with the migrator role until invitations exist, then sign in
through the API like any user.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.ids import uuid7
from agentops_server.security.passwords import hash_password
from tests.conftest import PASSWORD, FakeClock, bearer, register_user

TENANT = "/api/v1/tenant"
MEMBERS = "/api/v1/tenant/members"


@dataclass(frozen=True)
class Member:
    user_id: str
    email: str
    tenant_id: str
    headers: dict[str, str]
    refresh_token: str


type AddMember = Callable[..., Awaitable[Member]]


@cache
def _password_hash() -> str:
    return hash_password(PASSWORD)


async def login(client: AsyncClient, user_id: str, email: str, tenant_id: str) -> Member:
    response = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD, "tenant_id": tenant_id}
    )
    assert response.status_code == 200, response.text
    return Member(
        user_id=user_id,
        email=email,
        tenant_id=tenant_id,
        headers=bearer(response.json()["data"]["access_token"]),
        refresh_token=response.cookies["agentops_refresh"],
    )


async def insert_membership(
    admin: AsyncConnection, clock: FakeClock, tenant_id: str, user_id: str, role: str
) -> None:
    await admin.execute(
        text(
            "INSERT INTO memberships (tenant_id, user_id, role, created_at) "
            "VALUES (:tenant, :user, :role, :at)"
        ),
        {"tenant": tenant_id, "user": user_id, "role": role, "at": clock.now},
    )
    await admin.commit()


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


@pytest.fixture
async def owner(client: AsyncClient) -> Member:
    registered = await register_user(client)
    return Member(
        user_id=registered["user_id"],
        email="owner@example.com",
        tenant_id=registered["tenant_id"],
        headers=bearer(registered["access_token"]),
        refresh_token=registered["refresh_token"],
    )


@pytest.fixture
def add_member(
    client: AsyncClient, admin: AsyncConnection, clock: FakeClock, owner: Member
) -> AddMember:
    """Creates a user with a membership in the owner's tenant and signs them in there."""
    counter = [0]

    async def add(role: str, email: str | None = None, tenant_id: str | None = None) -> Member:
        counter[0] += 1
        email = email or f"user{counter[0]}@example.com"
        tenant_id = tenant_id or owner.tenant_id
        user_id = uuid7()
        await admin.execute(
            text("INSERT INTO users (id, email, password_hash) VALUES (:id, :email, :hash)"),
            {"id": user_id, "email": email, "hash": _password_hash()},
        )
        await insert_membership(admin, clock, tenant_id, str(user_id), role)
        # Distinct membership timestamps keep the members listing order obvious.
        clock.advance(1)
        return await login(client, str(user_id), email, tenant_id)

    return add


async def role_of(admin: AsyncConnection, tenant_id: str, user_id: str) -> str | None:
    role: str | None = await admin.scalar(
        text("SELECT role FROM memberships WHERE tenant_id = :t AND user_id = :u"),
        {"t": tenant_id, "u": user_id},
    )
    await admin.rollback()
    return role
