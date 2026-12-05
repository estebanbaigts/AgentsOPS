"""Invitations: created, listed and revoked by tenant admins through the app role, accepted
through the auth role because the invitee is not a member of the tenant yet.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import insert, select, tuple_, update
from sqlalchemy.exc import IntegrityError

from agentops_server.core.errors import ConflictError, NotFoundError
from agentops_server.core.ids import uuid7
from agentops_server.core.pagination import decode_cursor, split_page
from agentops_server.db.tables import invitations, memberships, tenants, users
from agentops_server.modules.context import RequestContext
from agentops_server.security.audit import AuditAction
from agentops_server.security.principal import (
    Principal,
    invalidate_membership_cache,
    require_locked_role,
    require_user_id,
)
from agentops_server.security.tokens import hash_opaque_token, new_opaque_token

INVITATION_TTL: Final = timedelta(days=7)

_LISTED_COLUMNS = (
    invitations.c.id,
    invitations.c.email,
    invitations.c.role,
    invitations.c.invited_by,
    invitations.c.created_at,
    invitations.c.expires_at,
    invitations.c.accepted_at,
    invitations.c.revoked_at,
)


class AlreadyMemberError(ConflictError):
    code, title = "already_member", "The user is already a member of this tenant"


class InvitationPendingError(ConflictError):
    code, title = "invitation_pending", "Another invitation for this email was just created"


class InvitationAcceptedError(ConflictError):
    code, title = "invitation_accepted", "The invitation was already accepted"


class InvitationInvalidError(NotFoundError):
    code, title = "invitation_invalid", "Invitation not found or no longer valid"


def _status(now: datetime, row: Mapping[Any, Any]) -> str:
    if row["accepted_at"] is not None:
        return "accepted"
    if row["revoked_at"] is not None:
        return "revoked"
    return "expired" if row["expires_at"] <= now else "pending"


async def create(
    ctx: RequestContext, principal: Principal, *, email: str, role: str
) -> dict[str, Any]:
    tenant_id = principal.tenant_id
    invitation_id, token = uuid7(), new_opaque_token()
    expires_at = ctx.now + INVITATION_TTL
    async with ctx.db.tenant_session(tenant_id) as session:
        # Under the lock, a removal or demotion either sees this invitation or refuses it.
        await require_locked_role(session, tenant_id, require_user_id(principal), "admin")
        member = await session.scalar(
            select(memberships.c.user_id)
            .join(users, users.c.id == memberships.c.user_id)
            .where(memberships.c.tenant_id == tenant_id, users.c.email == email)
        )
        if member is not None:
            raise AlreadyMemberError()
        await session.execute(
            update(invitations)
            .where(
                invitations.c.tenant_id == tenant_id,
                invitations.c.email == email,
                invitations.c.accepted_at.is_(None),
                invitations.c.revoked_at.is_(None),
            )
            .values(revoked_at=ctx.now)
        )
        try:
            await session.execute(
                insert(invitations).values(
                    id=invitation_id,
                    tenant_id=tenant_id,
                    email=email,
                    role=role,
                    token_hash=hash_opaque_token(token),
                    invited_by=principal.user_id,
                    created_at=ctx.now,
                    expires_at=expires_at,
                )
            )
        except IntegrityError:
            # A concurrent invite of the same email committed first.
            raise InvitationPendingError() from None
        await ctx.audit(
            session,
            AuditAction.INVITATION_CREATED,
            tenant_id=tenant_id,
            actor_user_id=principal.user_id,
            target_type="invitation",
            target_id=invitation_id,
            details={"role": role},
        )
        await session.commit()
    return {
        "id": invitation_id,
        "email": email,
        "role": role,
        "expires_at": expires_at,
        "token": token,
    }


async def list_invitations(
    ctx: RequestContext, principal: Principal, *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        select(*_LISTED_COLUMNS)
        .where(invitations.c.tenant_id == principal.tenant_id)
        .order_by(invitations.c.created_at.desc(), invitations.c.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        query = query.where(
            tuple_(invitations.c.created_at, invitations.c.id) < decode_cursor(cursor)
        )
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    items, next_cursor = split_page(rows, limit)
    for item in items:
        item["status"] = _status(ctx.now, item)
        del item["accepted_at"], item["revoked_at"]
    return items, next_cursor


async def revoke(ctx: RequestContext, principal: Principal, invitation_id: UUID) -> None:
    tenant_id = principal.tenant_id
    async with ctx.db.tenant_session(tenant_id) as session:
        revoked = await session.scalar(
            update(invitations)
            .where(
                invitations.c.id == invitation_id,
                invitations.c.tenant_id == tenant_id,
                invitations.c.accepted_at.is_(None),
                invitations.c.revoked_at.is_(None),
            )
            .values(revoked_at=ctx.now)
            .returning(invitations.c.id)
        )
        if revoked is None:
            row = (
                await session.execute(
                    select(invitations.c.accepted_at).where(
                        invitations.c.id == invitation_id, invitations.c.tenant_id == tenant_id
                    )
                )
            ).one_or_none()
            if row is None:
                raise NotFoundError()
            if row.accepted_at is not None:
                raise InvitationAcceptedError()
            # Already revoked: idempotent, nothing to audit.
            return
        await ctx.audit(
            session,
            AuditAction.INVITATION_REVOKED,
            tenant_id=tenant_id,
            actor_user_id=principal.user_id,
            target_type="invitation",
            target_id=invitation_id,
        )
        await session.commit()


async def accept(ctx: RequestContext, principal: Principal, token: str) -> dict[str, Any]:
    user_id = require_user_id(principal)
    async with ctx.db.auth_session() as session:
        invitation = (
            await session.execute(
                select(
                    invitations.c.id,
                    invitations.c.tenant_id,
                    invitations.c.email,
                    invitations.c.role,
                    invitations.c.expires_at,
                    invitations.c.accepted_at,
                    invitations.c.revoked_at,
                    tenants.c.deleted_at,
                )
                .join(tenants, tenants.c.id == invitations.c.tenant_id)
                .where(invitations.c.token_hash == hash_opaque_token(token))
                .with_for_update(of=invitations)
            )
        ).one_or_none()
        email = await session.scalar(select(users.c.email).where(users.c.id == user_id))
        # One answer for every reason, so a token reveals nothing about its invitation.
        if (
            invitation is None
            or _status(ctx.now, invitation._mapping) != "pending"
            or invitation.deleted_at is not None
            or invitation.email.lower() != (email or "").lower()
        ):
            raise InvitationInvalidError()
        tenant_id = invitation.tenant_id
        member = await session.scalar(
            select(memberships.c.user_id).where(
                memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id
            )
        )
        if member is not None:
            raise AlreadyMemberError()
        await session.execute(
            insert(memberships).values(
                tenant_id=tenant_id, user_id=user_id, role=invitation.role, created_at=ctx.now
            )
        )
        await session.execute(
            update(invitations)
            .where(invitations.c.id == invitation.id)
            .values(accepted_at=ctx.now, accepted_by=user_id)
        )
        await ctx.audit(
            session,
            AuditAction.INVITATION_ACCEPTED,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            target_type="invitation",
            target_id=invitation.id,
            details={"role": invitation.role},
        )
        await session.commit()
    # A former member's stale token may have cached "no membership" for this tenant.
    await invalidate_membership_cache(ctx.redis, tenant_id, user_id)
    return {"tenant_id": tenant_id, "role": invitation.role}
