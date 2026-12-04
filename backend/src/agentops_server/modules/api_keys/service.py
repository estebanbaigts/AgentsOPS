"""API key lifecycle in the caller's tenant, through the RLS bound app role."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import insert, select, tuple_, update

from agentops_server.core.errors import NotFoundError, ValidationFailedError
from agentops_server.core.ids import uuid7
from agentops_server.core.pagination import decode_cursor, encode_cursor
from agentops_server.db.tables import api_keys
from agentops_server.modules.context import RequestContext
from agentops_server.security.api_keys import generate_api_key
from agentops_server.security.audit import AuditAction
from agentops_server.security.principal import Principal

Scope = Literal["ingest", "read"]

# Every column but the secret hash and its pepper version.
_PUBLIC_COLUMNS = (
    api_keys.c.id,
    api_keys.c.name,
    api_keys.c.prefix,
    api_keys.c.scopes,
    api_keys.c.created_by,
    api_keys.c.created_at,
    api_keys.c.expires_at,
    api_keys.c.revoked_at,
    api_keys.c.last_used_at,
)


async def create(
    ctx: RequestContext,
    principal: Principal,
    *,
    name: str,
    scopes: list[Scope],
    expires_at: datetime | None,
) -> dict[str, Any]:
    if expires_at is not None and expires_at <= ctx.now:
        raise ValidationFailedError("expires_at must be in the future")
    peppers = ctx.settings.api_key_pepper_bytes()
    generated = generate_api_key(peppers, max(peppers))
    key_id = uuid7()
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        await session.execute(
            insert(api_keys).values(
                id=key_id,
                tenant_id=principal.tenant_id,
                name=name,
                prefix=generated.prefix,
                secret_hash=generated.secret_hash,
                pepper_version=generated.pepper_version,
                scopes=scopes,
                created_by=principal.user_id,
                created_at=ctx.now,
                expires_at=expires_at,
            )
        )
        await ctx.audit(
            session,
            AuditAction.API_KEY_CREATED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="api_key",
            target_id=key_id,
            details={"name": name, "scopes": scopes, "prefix": generated.prefix},
        )
        await session.commit()
    return {
        "id": key_id,
        "name": name,
        "prefix": generated.prefix,
        "scopes": scopes,
        "created_at": ctx.now,
        "expires_at": expires_at,
        "key": generated.full_key,
    }


async def list_keys(
    ctx: RequestContext, principal: Principal, *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        select(*_PUBLIC_COLUMNS)
        .where(api_keys.c.tenant_id == principal.tenant_id)
        .order_by(api_keys.c.created_at.desc(), api_keys.c.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        query = query.where(tuple_(api_keys.c.created_at, api_keys.c.id) < decode_cursor(cursor))
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    items = [dict(row._mapping) for row in rows[:limit]]
    if len(rows) <= limit:
        return items, None
    last = rows[limit - 1]
    return items, encode_cursor(last.created_at, last.id)


async def revoke(ctx: RequestContext, principal: Principal, key_id: UUID) -> None:
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        revoked = (
            await session.scalars(
                update(api_keys)
                .where(
                    api_keys.c.id == key_id,
                    api_keys.c.tenant_id == principal.tenant_id,
                    api_keys.c.revoked_at.is_(None),
                )
                .values(revoked_at=ctx.now)
                .returning(api_keys.c.id)
            )
        ).one_or_none()
        if revoked is None:
            exists = await session.scalar(
                select(api_keys.c.id).where(
                    api_keys.c.id == key_id, api_keys.c.tenant_id == principal.tenant_id
                )
            )
            if exists is None:
                raise NotFoundError()
            # Already revoked: idempotent, nothing to audit.
            return
        await ctx.audit(
            session,
            AuditAction.API_KEY_REVOKED,
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            target_type="api_key",
            target_id=key_id,
        )
        await session.commit()
