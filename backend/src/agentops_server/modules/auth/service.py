"""Register, login, refresh rotation, logout, password change and tenant switch.

All queries run through the auth role, which bypasses RLS: the tenant is not known
yet, or the change spans every tenant of the user. Failed logins and refresh reuse
commit their audit row before the request fails.
"""

import re
import secrets
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.errors import (
    AppError,
    AuthenticationError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from agentops_server.core.ids import uuid7
from agentops_server.db.tables import memberships, refresh_tokens, tenants, users
from agentops_server.modules.context import RequestContext
from agentops_server.security.audit import MAX_USER_AGENT_CHARS, AuditAction, inet_or_none
from agentops_server.security.passwords import (
    HashingBusyError,
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    run_bounded,
    validate_password_policy,
    verify_dummy,
    verify_password,
)
from agentops_server.security.principal import (
    Principal,
    fetch_membership_state,
    invalidate_principal_cache,
)
from agentops_server.security.tokens import hash_opaque_token, issue_access_token, new_opaque_token

REFRESH_TTL: Final = timedelta(days=14)
# Concurrent tabs or a retried request may present the token rotated just before.
REFRESH_GRACE: Final = timedelta(seconds=30)
SLUG_BASE_CHARS: Final = 56
_SLUG_SUFFIX_ALPHABET: Final = string.ascii_lowercase + string.digits
_NOT_SLUG_CHARS: Final = re.compile(r"[^a-z0-9]+")


class InvalidCredentialsError(AuthenticationError):
    code, title = "invalid_credentials", "Invalid credentials"


class EmailTakenError(ConflictError):
    code, title = "email_taken", "Email already registered"


class WeakPasswordError(AppError):
    status, code, title = 422, "weak_password", "Password does not meet the password policy"


class NoActiveTenantError(PermissionDeniedError):
    code, title = "no_active_tenant", "No active tenant"


class RefreshInProgressError(ConflictError):
    code, title = "refresh_in_progress", "Refresh already in progress"


class InvalidPasswordError(PermissionDeniedError):
    code, title = "invalid_password", "Current password is incorrect"


@dataclass(frozen=True, slots=True)
class IssuedSession:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    user_id: UUID
    tenant_id: UUID


async def _hashing[*Ts, T](fn: Callable[[*Ts], T], *args: *Ts) -> T:
    try:
        return await run_bounded(fn, *args)
    except HashingBusyError:
        raise ServiceUnavailableError(headers={"Retry-After": "1"}) from None


def _check_policy(password: str) -> None:
    try:
        validate_password_policy(password)
    except PasswordPolicyError:
        raise WeakPasswordError() from None


def _slug(tenant_name: str) -> str:
    base = _NOT_SLUG_CHARS.sub("-", tenant_name.lower()).strip("-")[:SLUG_BASE_CHARS].strip("-")
    suffix = "".join(secrets.choice(_SLUG_SUFFIX_ALPHABET) for _ in range(6))
    return f"{base or 'tenant'}-{suffix}"


def _access_token(ctx: RequestContext, user_id: UUID, tenant_id: UUID, tv: int) -> str:
    secret = ctx.settings.jwt_secret.get_secret_value().encode()
    return issue_access_token(secret, user_id, tenant_id, tv, now=int(ctx.now.timestamp()))


async def _new_refresh_token(
    session: AsyncSession,
    ctx: RequestContext,
    user_id: UUID,
    tenant_id: UUID,
    family_id: UUID | None = None,
) -> tuple[UUID, str]:
    token, row_id = new_opaque_token(), uuid7()
    await session.execute(
        insert(refresh_tokens).values(
            id=row_id,
            user_id=user_id,
            tenant_id=tenant_id,
            family_id=family_id or uuid7(),
            token_hash=hash_opaque_token(token),
            created_at=ctx.now,
            expires_at=ctx.now + REFRESH_TTL,
            ip=inet_or_none(ctx.ip),
            user_agent=None if ctx.user_agent is None else ctx.user_agent[:MAX_USER_AGENT_CHARS],
        )
    )
    return row_id, token


async def _lock_user(session: AsyncSession, user_id: UUID) -> None:
    """Serializes refresh and revocation per user: a revoke then sees every refreshed token."""
    # NO KEY UPDATE conflicts with UPDATE users but not with the foreign key checks of inserts.
    await session.execute(
        select(users.c.id).where(users.c.id == user_id).with_for_update(key_share=True)
    )


async def _revoke_family(session: AsyncSession, ctx: RequestContext, family_id: UUID) -> None:
    await session.execute(
        update(refresh_tokens)
        .where(refresh_tokens.c.family_id == family_id, refresh_tokens.c.revoked_at.is_(None))
        .values(revoked_at=ctx.now)
    )


async def _revoke_all_families(session: AsyncSession, ctx: RequestContext, user_id: UUID) -> None:
    await session.execute(
        update(refresh_tokens)
        .where(refresh_tokens.c.user_id == user_id, refresh_tokens.c.revoked_at.is_(None))
        .values(revoked_at=ctx.now)
    )


async def _revoke_own_family(
    session: AsyncSession, ctx: RequestContext, user_id: UUID, raw_token: str | None
) -> None:
    if not raw_token:
        return
    row = (
        await session.execute(
            select(refresh_tokens.c.family_id, refresh_tokens.c.user_id).where(
                refresh_tokens.c.token_hash == hash_opaque_token(raw_token)
            )
        )
    ).one_or_none()
    if row is not None and row.user_id == user_id:
        await _revoke_family(session, ctx, row.family_id)


async def register(
    ctx: RequestContext,
    *,
    email: str,
    password: str,
    display_name: str | None,
    tenant_name: str,
) -> IssuedSession:
    _check_policy(password)
    password_hash = await _hashing(hash_password, password)
    user_id, tenant_id = uuid7(), uuid7()
    async with ctx.db.auth_session() as session:
        try:
            await session.execute(
                insert(users).values(
                    id=user_id,
                    email=email,
                    password_hash=password_hash,
                    display_name=display_name,
                    token_version=0,
                    created_at=ctx.now,
                )
            )
        except IntegrityError:
            raise EmailTakenError() from None
        await session.execute(
            insert(tenants).values(id=tenant_id, name=tenant_name, slug=_slug(tenant_name))
        )
        await session.execute(
            insert(memberships).values(
                tenant_id=tenant_id, user_id=user_id, role="owner", created_at=ctx.now
            )
        )
        _, refresh_token = await _new_refresh_token(session, ctx, user_id, tenant_id)
        await ctx.audit(
            session,
            AuditAction.REGISTER,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
        )
        await session.commit()
    return IssuedSession(
        _access_token(ctx, user_id, tenant_id, 0), refresh_token, user_id, tenant_id
    )


async def _login_failed(
    session: AsyncSession, ctx: RequestContext, user_id: UUID | None, reason: str
) -> None:
    await ctx.audit(
        session,
        AuditAction.LOGIN_FAILED,
        tenant_id=None,
        target_type=None if user_id is None else "user",
        target_id=user_id,
        details={"reason": reason},
    )
    await session.commit()


async def login(
    ctx: RequestContext, *, email: str, password: str, tenant_id: UUID | None
) -> IssuedSession:
    async with ctx.db.auth_session() as session:
        user = (
            await session.execute(
                select(
                    users.c.id, users.c.password_hash, users.c.is_active, users.c.token_version
                ).where(users.c.email == email)
            )
        ).one_or_none()
        # No transaction stays open during the Argon2 work.
        await session.rollback()
        if user is None:
            await _hashing(verify_dummy, password)
            await _login_failed(session, ctx, None, "unknown_email")
            raise InvalidCredentialsError()
        if not await _hashing(verify_password, user.password_hash, password):
            await _login_failed(session, ctx, user.id, "wrong_password")
            raise InvalidCredentialsError()
        if not user.is_active:
            await _login_failed(session, ctx, user.id, "inactive")
            raise InvalidCredentialsError()
        changes: dict[str, Any] = {"last_login_at": ctx.now}
        if needs_rehash(user.password_hash):
            changes["password_hash"] = await _hashing(hash_password, password)

        live = (
            await session.scalars(
                select(memberships.c.tenant_id)
                .join(tenants, tenants.c.id == memberships.c.tenant_id)
                .where(memberships.c.user_id == user.id, tenants.c.deleted_at.is_(None))
                .order_by(memberships.c.created_at, memberships.c.tenant_id)
            )
        ).all()
        if tenant_id is not None and tenant_id not in live:
            await _login_failed(session, ctx, user.id, "not_a_member")
            raise InvalidCredentialsError()
        if not live:
            await _login_failed(session, ctx, user.id, "no_active_tenant")
            raise NoActiveTenantError()
        chosen = tenant_id or live[0]

        # Fails when a password change or logout-all committed during the Argon2 work.
        current = await session.scalar(
            update(users)
            .where(users.c.id == user.id, users.c.token_version == user.token_version)
            .values(**changes)
            .returning(users.c.id)
        )
        if current is None:
            await _login_failed(session, ctx, user.id, "stale_password")
            raise InvalidCredentialsError()
        _, refresh_token = await _new_refresh_token(session, ctx, user.id, chosen)
        await ctx.audit(
            session,
            AuditAction.LOGIN_SUCCEEDED,
            tenant_id=chosen,
            actor_user_id=user.id,
            target_type="user",
            target_id=user.id,
        )
        await session.commit()
    return IssuedSession(
        _access_token(ctx, user.id, chosen, user.token_version), refresh_token, user.id, chosen
    )


async def refresh(ctx: RequestContext, raw_token: str) -> IssuedSession:
    token_hash = hash_opaque_token(raw_token)
    async with ctx.db.auth_session() as session:
        user_id = await session.scalar(
            select(refresh_tokens.c.user_id).where(refresh_tokens.c.token_hash == token_hash)
        )
        if user_id is None:
            raise AuthenticationError()
        await _lock_user(session, user_id)
        row = (
            await session.execute(
                select(
                    refresh_tokens.c.id,
                    refresh_tokens.c.user_id,
                    refresh_tokens.c.tenant_id,
                    refresh_tokens.c.family_id,
                    refresh_tokens.c.expires_at,
                    refresh_tokens.c.rotated_at,
                    refresh_tokens.c.revoked_at,
                    refresh_tokens.c.replaced_by,
                )
                .where(refresh_tokens.c.token_hash == token_hash)
                .with_for_update()
            )
        ).one_or_none()
        if row is None or row.revoked_at is not None or row.expires_at <= ctx.now:
            raise AuthenticationError()

        if row.rotated_at is not None:
            successor = (
                await session.execute(
                    select(refresh_tokens.c.rotated_at, refresh_tokens.c.revoked_at).where(
                        refresh_tokens.c.id == row.replaced_by
                    )
                )
            ).one_or_none()
            if (
                successor is not None
                and successor.revoked_at is None
                and successor.rotated_at is None
                and ctx.now - row.rotated_at < REFRESH_GRACE
            ):
                raise RefreshInProgressError()
            await _revoke_family(session, ctx, row.family_id)
            await ctx.audit(
                session,
                AuditAction.REFRESH_REUSE_DETECTED,
                tenant_id=row.tenant_id,
                actor_user_id=row.user_id,
                target_type="refresh_family",
                target_id=row.family_id,
            )
            await session.commit()
            raise AuthenticationError()

        state = await fetch_membership_state(session, row.user_id, row.tenant_id)
        if state is None:
            await _revoke_family(session, ctx, row.family_id)
            await session.commit()
            raise AuthenticationError()

        new_id, refresh_token = await _new_refresh_token(
            session, ctx, row.user_id, row.tenant_id, row.family_id
        )
        await session.execute(
            update(refresh_tokens)
            .where(refresh_tokens.c.id == row.id)
            .values(rotated_at=ctx.now, replaced_by=new_id)
        )
        await session.commit()
    return IssuedSession(
        _access_token(ctx, row.user_id, row.tenant_id, state["tv"]),
        refresh_token,
        row.user_id,
        row.tenant_id,
    )


def _user_id(principal: Principal) -> UUID:
    if principal.user_id is None:
        raise PermissionDeniedError()
    return principal.user_id


async def logout(ctx: RequestContext, principal: Principal, raw_token: str | None) -> None:
    user_id = _user_id(principal)
    async with ctx.db.auth_session() as session:
        await _lock_user(session, user_id)
        await _revoke_own_family(session, ctx, user_id, raw_token)
        await ctx.audit(
            session, AuditAction.LOGOUT, tenant_id=principal.tenant_id, actor_user_id=user_id
        )
        await session.commit()


async def logout_all(ctx: RequestContext, principal: Principal) -> None:
    user_id = _user_id(principal)
    async with ctx.db.auth_session() as session:
        await session.execute(
            update(users)
            .where(users.c.id == user_id)
            .values(token_version=users.c.token_version + 1)
        )
        await _revoke_all_families(session, ctx, user_id)
        await ctx.audit(
            session, AuditAction.LOGOUT_ALL, tenant_id=principal.tenant_id, actor_user_id=user_id
        )
        await session.commit()
    await invalidate_principal_cache(ctx.redis, user_id)


async def change_password(
    ctx: RequestContext, principal: Principal, *, current_password: str, new_password: str
) -> IssuedSession:
    user_id = _user_id(principal)
    async with ctx.db.auth_session() as session:
        stored = (
            await session.scalars(select(users.c.password_hash).where(users.c.id == user_id))
        ).one()
        await session.rollback()
        if not await _hashing(verify_password, stored, current_password):
            raise InvalidPasswordError()
        _check_policy(new_password)
        new_hash = await _hashing(hash_password, new_password)
        token_version = (
            await session.scalars(
                update(users)
                .where(users.c.id == user_id)
                .values(password_hash=new_hash, token_version=users.c.token_version + 1)
                .returning(users.c.token_version)
            )
        ).one()
        await _revoke_all_families(session, ctx, user_id)
        _, refresh_token = await _new_refresh_token(session, ctx, user_id, principal.tenant_id)
        await ctx.audit(
            session,
            AuditAction.PASSWORD_CHANGED,
            tenant_id=principal.tenant_id,
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
        )
        await session.commit()
    await invalidate_principal_cache(ctx.redis, user_id)
    return IssuedSession(
        _access_token(ctx, user_id, principal.tenant_id, token_version),
        refresh_token,
        user_id,
        principal.tenant_id,
    )


async def switch_tenant(
    ctx: RequestContext, principal: Principal, tenant_id: UUID, raw_token: str | None
) -> IssuedSession:
    user_id = _user_id(principal)
    async with ctx.db.auth_session() as session:
        await _lock_user(session, user_id)
        state = await fetch_membership_state(session, user_id, tenant_id)
        if state is None:
            # 404 whether the tenant is missing or not the caller's: existence stays hidden.
            raise NotFoundError()
        await _revoke_own_family(session, ctx, user_id, raw_token)
        _, refresh_token = await _new_refresh_token(session, ctx, user_id, tenant_id)
        await ctx.audit(
            session,
            AuditAction.TENANT_SWITCHED,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            details={"from_tenant_id": str(principal.tenant_id)},
        )
        await session.commit()
    return IssuedSession(
        _access_token(ctx, user_id, tenant_id, state["tv"]), refresh_token, user_id, tenant_id
    )


async def me(ctx: RequestContext, principal: Principal) -> dict[str, Any]:
    user_id = _user_id(principal)
    async with ctx.db.auth_session() as session:
        user = (
            await session.execute(
                select(users.c.id, users.c.email, users.c.display_name).where(users.c.id == user_id)
            )
        ).one()
        rows = (
            await session.execute(
                select(memberships.c.tenant_id, memberships.c.role, tenants.c.name, tenants.c.slug)
                .join(tenants, tenants.c.id == memberships.c.tenant_id)
                .where(memberships.c.user_id == user_id, tenants.c.deleted_at.is_(None))
                .order_by(memberships.c.created_at, memberships.c.tenant_id)
            )
        ).all()
    active = next((row for row in rows if row.tenant_id == principal.tenant_id), None)
    if active is None:
        # The tenant was deleted while the principal cache still held it.
        raise AuthenticationError()
    return {
        "user": {"id": user.id, "email": user.email, "display_name": user.display_name},
        "tenant": {"id": active.tenant_id, "name": active.name, "slug": active.slug},
        "role": principal.role,
        "memberships": [
            {"tenant_id": row.tenant_id, "name": row.name, "slug": row.slug, "role": row.role}
            for row in rows
        ],
    }
