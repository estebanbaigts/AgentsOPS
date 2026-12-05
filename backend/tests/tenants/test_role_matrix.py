"""Caller role x target role (x new role) for member management, against an oracle.

The tenant always keeps two other owners, so the last owner rule never decides here.
"""

import itertools

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.security.principal import ROLE_RANKS
from tests.conftest import FakeClock
from tests.tenants.conftest import MEMBERS, AddMember, insert_membership, role_of

ROLES = ("owner", "admin", "member", "viewer")


def _allowed(caller: str, *roles: str) -> bool:
    rank = ROLE_RANKS[caller]
    return rank >= ROLE_RANKS["admin"] and all(ROLE_RANKS[role] <= rank for role in roles)


async def _set_role(admin: AsyncConnection, tenant_id: str, user_id: str, role: str) -> None:
    await admin.execute(
        text("UPDATE memberships SET role = :role WHERE tenant_id = :t AND user_id = :u"),
        {"role": role, "t": tenant_id, "u": user_id},
    )
    await admin.commit()


@pytest.mark.parametrize("caller_role", ROLES)
async def test_patch_matrix(
    client: AsyncClient, add_member: AddMember, admin: AsyncConnection, caller_role: str
) -> None:
    await add_member("owner")
    caller = await add_member(caller_role)
    target = await add_member("viewer")
    for current, new in itertools.product(ROLES, ROLES):
        await _set_role(admin, caller.tenant_id, target.user_id, current)
        response = await client.patch(
            f"{MEMBERS}/{target.user_id}", headers=caller.headers, json={"role": new}
        )
        allowed = _allowed(caller_role, current, new)
        case = (caller_role, current, new)
        assert response.status_code == (200 if allowed else 403), case
        stored = await role_of(admin, caller.tenant_id, target.user_id)
        assert stored == (new if allowed else current), case


@pytest.mark.parametrize("caller_role", ROLES)
async def test_delete_matrix(
    client: AsyncClient,
    add_member: AddMember,
    admin: AsyncConnection,
    clock: FakeClock,
    caller_role: str,
) -> None:
    await add_member("owner")
    caller = await add_member(caller_role)
    target = await add_member("viewer")
    for current in ROLES:
        await _set_role(admin, caller.tenant_id, target.user_id, current)
        response = await client.delete(f"{MEMBERS}/{target.user_id}", headers=caller.headers)
        allowed = _allowed(caller_role, current)
        assert response.status_code == (204 if allowed else 403), (caller_role, current)
        stored = await role_of(admin, caller.tenant_id, target.user_id)
        assert stored == (None if allowed else current), (caller_role, current)
        if allowed:
            await insert_membership(admin, clock, caller.tenant_id, target.user_id, current)
