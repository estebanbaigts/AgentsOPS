"""Tenant settings, members and ownership in the caller's tenant, through the RLS bound app role.

Every membership change first locks the tenant row, then reads the current roles, so
concurrent demotions or removals can never leave the tenant without an owner.
"""

from typing import Any, Final
from uuid import UUID

from sqlalchemy import Select, delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from agentops_server.core.pagination import decode_cursor, split_page
from agentops_server.db.tables import api_keys, invitations, memberships, tenants, users
from agentops_server.modules.context import RequestContext
from agentops_server.security.audit import AuditAction
from agentops_server.security.principal import (
    ROLE_RANKS,
    Principal,
    invalidate_membership_cache,
    require_locked_role,
    require_user_id,
)
from agentops_server.security.revocation import lock_user, revoke_refresh_tokens

OWNER_SETTINGS: Final = frozenset({"allowed_providers", "quotas"})

_TENANT_COLUMNS = (
    tenants.c.id,
    tenants.c.name,
    tenants.c.slug,
    tenants.c.is_demo,
    tenants.c.retention_days,
    tenants.c.redaction_config,
    tenants.c.allowed_providers,
    tenants.c.quotas,
    tenants.c.created_at,
)
_MEMBER_COLUMNS = (
    memberships.c.user_id,
    users.c.email,
    users.c.display_name,
    memberships.c.role,
    memberships.c.created_at,
)


class LastOwnerError(ConflictError):
    code, title = "last_owner", "The tenant must keep at least one owner"


class SlugMismatchError(ValidationFailedError):
    code, title = "slug_mismatch", "The slug does not match the tenant"


class TenantDeletedError(ConflictError):
    code, title = "tenant_deleted", "Tenant deletion already started"


def _members(tenant_id: UUID) -> Select[Any]:
    return (
        select(*_MEMBER_COLUMNS)
        .join(users, users.c.id == memberships.c.user_id)
        .where(memberships.c.tenant_id == tenant_id)
    )


async def _locked_roles(
    session: AsyncSession, tenant_id: UUID, caller_id: UUID, target_id: UUID
) -> tuple[str, str]:
    """The caller's and the target's current roles, read under the tenant row lock."""
    caller_role = await require_locked_role(session, tenant_id, caller_id, "admin")
    target_role = await session.scalar(
        select(memberships.c.role).where(
            memberships.c.tenant_id == tenant_id, memberships.c.user_id == target_id
        )
    )
    if target_role is None:
        raise NotFoundError()
    return caller_role, target_role


async def _revoke_invitations_above(
    ctx: RequestContext, session: AsyncSession, principal: Principal, user_id: UUID, rank: int
) -> None:
    """A demoted or removed admin's pending invitations must not hand back what they lost."""
    revoked = await session.scalars(
        update(invitations)
        .where(
            invitations.c.tenant_id == principal.tenant_id,
            invitations.c.invited_by == user_id,
            invitations.c.accepted_at.is_(None),
            invitations.c.revoked_at.is_(None),
            invitations.c.role.in_([role for role, r in ROLE_RANKS.items() if r > rank]),
        )
        .values(revoked_at=ctx.now)
        .returning(invitations.c.id)
    )
    for invitation_id in revoked.all():
        await ctx.audit(
            session,
            AuditAction.INVITATION_REVOKED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="invitation",
            target_id=invitation_id,
        )


def _check_ranks(caller_role: str, *roles: str) -> None:
    if any(ROLE_RANKS[role] > ROLE_RANKS[caller_role] for role in roles):
        raise PermissionDeniedError()


async def _check_not_last_owner(session: AsyncSession, tenant_id: UUID, role: str) -> None:
    if role != "owner":
        return
    owners = await session.scalar(
        select(func.count()).where(
            memberships.c.tenant_id == tenant_id, memberships.c.role == "owner"
        )
    )
    if owners == 1:
        raise LastOwnerError()


async def get_tenant(ctx: RequestContext, principal: Principal) -> dict[str, Any]:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        row = (
            await session.execute(
                select(*_TENANT_COLUMNS).where(tenants.c.id == principal.tenant_id)
            )
        ).one()
    return dict(row._mapping)


async def update_settings(
    ctx: RequestContext, principal: Principal, changes: dict[str, Any]
) -> dict[str, Any]:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        role = await require_locked_role(session, tenant_id, require_user_id(principal), "admin")
        current = (
            (await session.execute(select(*_TENANT_COLUMNS).where(tenants.c.id == tenant_id)))
            .one()
            ._mapping
        )
        changed = {field: value for field, value in changes.items() if current[field] != value}
        if changed.keys() & OWNER_SETTINGS and role != "owner":
            raise PermissionDeniedError()
        if changed:
            await session.execute(update(tenants).where(tenants.c.id == tenant_id).values(changed))
            await ctx.audit(
                session,
                AuditAction.TENANT_SETTINGS_UPDATED,
                tenant_id=tenant_id,
                actor_user_id=principal.user_id,
                target_type="tenant",
                target_id=tenant_id,
                details=changed,
            )
            await session.commit()
    return {**current, **changed}


async def delete_tenant(ctx: RequestContext, principal: Principal, slug: str) -> None:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        await require_locked_role(session, tenant_id, require_user_id(principal), "owner")
        row = (
            await session.execute(
                select(tenants.c.slug, tenants.c.deleted_at).where(tenants.c.id == tenant_id)
            )
        ).one()
        if row.slug != slug:
            raise SlugMismatchError()
        if row.deleted_at is not None:
            raise TenantDeletedError()
        await session.execute(
            update(tenants).where(tenants.c.id == tenant_id).values(deleted_at=ctx.now)
        )
        await ctx.audit(
            session,
            AuditAction.TENANT_DELETED,
            tenant_id=tenant_id,
            actor_user_id=principal.user_id,
            target_type="tenant",
            target_id=tenant_id,
        )
        members = (
            await session.scalars(
                select(memberships.c.user_id).where(memberships.c.tenant_id == tenant_id)
            )
        ).all()
        await session.commit()
    # A refresh that slips past this already fails on deleted_at.
    async with ctx.db.auth_session() as session:
        await revoke_refresh_tokens(session, ctx.now, tenant_id=tenant_id)
        await session.commit()
    await invalidate_membership_cache(ctx.redis, tenant_id, *members)


async def list_members(
    ctx: RequestContext, principal: Principal, *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        _members(principal.tenant_id)
        .order_by(memberships.c.created_at.desc(), memberships.c.user_id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        query = query.where(
            tuple_(memberships.c.created_at, memberships.c.user_id) < decode_cursor(cursor)
        )
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    return split_page(rows, limit, id_key="user_id")


async def change_role(
    ctx: RequestContext, principal: Principal, user_id: UUID, role: str
) -> dict[str, Any]:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        caller_role, current = await _locked_roles(
            session, tenant_id, require_user_id(principal), user_id
        )
        _check_ranks(caller_role, current, role)
        if role != current:
            await _check_not_last_owner(session, tenant_id, current)
            await session.execute(
                update(memberships)
                .where(memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id)
                .values(role=role)
            )
            await ctx.audit(
                session,
                AuditAction.MEMBER_ROLE_CHANGED,
                tenant_id=tenant_id,
                actor_user_id=principal.user_id,
                target_type="user",
                target_id=user_id,
                details={"from": current, "to": role},
            )
            await _revoke_invitations_above(ctx, session, principal, user_id, ROLE_RANKS[role])
        member = (
            await session.execute(_members(tenant_id).where(memberships.c.user_id == user_id))
        ).one()
        await session.commit()
    if role != current:
        await invalidate_membership_cache(ctx.redis, tenant_id, user_id)
    return dict(member._mapping)


async def remove_member(ctx: RequestContext, principal: Principal, user_id: UUID) -> None:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        caller_role, current = await _locked_roles(
            session, tenant_id, require_user_id(principal), user_id
        )
        _check_ranks(caller_role, current)
        await _check_not_last_owner(session, tenant_id, current)
        await session.execute(
            delete(memberships).where(
                memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id
            )
        )
        await session.execute(
            update(api_keys)
            .where(
                api_keys.c.tenant_id == tenant_id,
                api_keys.c.created_by == user_id,
                api_keys.c.creator_removed_at.is_(None),
            )
            .values(creator_removed_at=ctx.now)
        )
        await ctx.audit(
            session,
            AuditAction.MEMBER_REMOVED,
            tenant_id=tenant_id,
            actor_user_id=principal.user_id,
            target_type="user",
            target_id=user_id,
            details={"role": current},
        )
        # Below every rank, so all the removed member's pending invitations go.
        await _revoke_invitations_above(ctx, session, principal, user_id, -1)
        await session.commit()
    # The same user row lock as refresh, so a refresh in flight is revoked too.
    async with ctx.db.auth_session() as session:
        await lock_user(session, user_id)
        await revoke_refresh_tokens(session, ctx.now, user_id=user_id, tenant_id=tenant_id)
        await session.commit()
    await invalidate_membership_cache(ctx.redis, tenant_id, user_id)


async def transfer_ownership(ctx: RequestContext, principal: Principal, user_id: UUID) -> None:
    tenant_id, caller_id = principal.tenant_id, require_user_id(principal)
    if user_id == caller_id:
        raise ValidationFailedError("ownership cannot be transferred to yourself")
    async with ctx.db.tenant_session(tenant_id) as session:
        caller_role, target_role = await _locked_roles(session, tenant_id, caller_id, user_id)
        if caller_role != "owner":
            raise PermissionDeniedError()
        for member, role in ((user_id, "owner"), (caller_id, "admin")):
            await session.execute(
                update(memberships)
                .where(memberships.c.tenant_id == tenant_id, memberships.c.user_id == member)
                .values(role=role)
            )
        await ctx.audit(
            session,
            AuditAction.TENANT_OWNERSHIP_TRANSFERRED,
            tenant_id=tenant_id,
            actor_user_id=caller_id,
            target_type="user",
            target_id=user_id,
            details={"previous_role": target_role},
        )
        await session.commit()
    await invalidate_membership_cache(ctx.redis, tenant_id, user_id, caller_id)
