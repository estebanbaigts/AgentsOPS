"""Refresh token revocation through the auth role, shared by auth and tenant administration."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.db.tables import refresh_tokens, users


async def lock_user(session: AsyncSession, user_id: UUID) -> None:
    """Serializes refresh and revocation per user: a revoke then sees every refreshed token."""
    # NO KEY UPDATE conflicts with UPDATE users but not with the foreign key checks of inserts.
    await session.execute(
        select(users.c.id).where(users.c.id == user_id).with_for_update(key_share=True)
    )


async def revoke_family(session: AsyncSession, now: datetime, family_id: UUID) -> None:
    await session.execute(
        update(refresh_tokens)
        .where(refresh_tokens.c.family_id == family_id, refresh_tokens.c.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def revoke_refresh_tokens(
    session: AsyncSession,
    now: datetime,
    *,
    user_id: UUID | None = None,
    tenant_id: UUID | None = None,
) -> None:
    """Revokes the live tokens of a user, of a tenant, or of a user in one tenant."""
    if user_id is None and tenant_id is None:
        raise ValueError("user_id or tenant_id is required")
    query = update(refresh_tokens).where(refresh_tokens.c.revoked_at.is_(None))
    if user_id is not None:
        query = query.where(refresh_tokens.c.user_id == user_id)
    if tenant_id is not None:
        query = query.where(refresh_tokens.c.tenant_id == tenant_id)
    await session.execute(query.values(revoked_at=now))
