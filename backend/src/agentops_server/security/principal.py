"""Who is calling: a user access JWT or an API key, resolved as FastAPI dependencies.

Every lookup goes through the auth role. A user's role is read from memberships on
each request through a short Redis cache, because the JWT carries no role.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Final, Literal, TypedDict
from uuid import UUID

import structlog
from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.config import Settings
from agentops_server.core.errors import AuthenticationError, PermissionDeniedError
from agentops_server.db.database import Database
from agentops_server.db.tables import api_keys, memberships, tenants, users
from agentops_server.security.api_keys import (
    SCHEME,
    InvalidApiKeyError,
    hash_secret,
    parse_api_key,
    verify_api_key,
)
from agentops_server.security.rate_limit import API_KEY_PRINCIPAL, USER_PRINCIPAL, RateLimiter
from agentops_server.security.tokens import InvalidTokenError, decode_access_token

ROLE_RANKS: Final = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}
CACHE_PREFIX: Final = "ao:principal:"
CACHE_TTL_SECONDS: Final = 5
# Written over an invalidated entry so a request that read the old state cannot cache it back.
STALE: Final = b"stale"
LAST_USED_RESOLUTION: Final = timedelta(minutes=1)

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Principal:
    kind: Literal["user", "api_key"]
    tenant_id: UUID
    user_id: UUID | None
    role: str | None = None
    api_key_id: UUID | None = None
    scopes: frozenset[str] = frozenset()


class MembershipState(TypedDict):
    tv: int
    role: str


def require_user_id(principal: Principal) -> UUID:
    """The calling user; API keys without a creator have none and are refused."""
    if principal.user_id is None:
        raise PermissionDeniedError()
    return principal.user_id


def unauthenticated() -> AuthenticationError:
    return AuthenticationError(headers={"WWW-Authenticate": "Bearer"})


async def fetch_membership_state(
    session: AsyncSession, user_id: UUID, tenant_id: UUID
) -> MembershipState | None:
    """The user's token version and role in the tenant, or None unless all of them are live."""
    row = (
        await session.execute(
            select(
                users.c.is_active, users.c.token_version, memberships.c.role, tenants.c.deleted_at
            )
            .select_from(
                users.join(memberships, memberships.c.user_id == users.c.id).join(
                    tenants, tenants.c.id == memberships.c.tenant_id
                )
            )
            .where(users.c.id == user_id, memberships.c.tenant_id == tenant_id)
        )
    ).one_or_none()
    if row is None or not row.is_active or row.deleted_at is not None:
        return None
    return {"tv": row.token_version, "role": row.role}


async def require_locked_role(
    session: AsyncSession, tenant_id: UUID, user_id: UUID, minimum: str
) -> str:
    """The user's current role under the tenant row lock, which every membership change takes.

    The cached principal may lag a removal or demotion committed just before the lock.
    """
    await session.execute(
        select(tenants.c.id).where(tenants.c.id == tenant_id).with_for_update(key_share=True)
    )
    role = await session.scalar(
        select(memberships.c.role).where(
            memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id
        )
    )
    if role is None or ROLE_RANKS[role] < ROLE_RANKS[minimum]:
        raise PermissionDeniedError()
    return str(role)


def _cache_key(user_id: UUID, tenant_id: UUID) -> str:
    return f"{CACHE_PREFIX}{user_id}:{tenant_id}"


async def _cached_membership_state(
    db: Database, redis: Redis, user_id: UUID, tenant_id: UUID
) -> MembershipState | None:
    key = _cache_key(user_id, tenant_id)
    try:
        cached = await redis.get(key)
    except RedisError:
        logger.warning("principal_cache_unavailable")
        cached = None
    if cached is not None and cached != STALE:
        state: MembershipState | None = json.loads(cached)
        return state
    async with db.auth_session() as session:
        state = await fetch_membership_state(session, user_id, tenant_id)
    if cached == STALE:
        return state
    try:
        await redis.set(key, json.dumps(state), ex=CACHE_TTL_SECONDS, nx=True)
    except RedisError:
        logger.warning("principal_cache_unavailable")
    return state


async def invalidate_principal_cache(redis: Redis, user_id: UUID) -> None:
    """Marks every cached tenant of the user stale, after a token_version change."""
    try:
        async for key in redis.scan_iter(match=f"{CACHE_PREFIX}{user_id}:*", count=500):
            # Overwriting keeps a removal marker alive, so a lookup in flight cannot cache back.
            await redis.set(key, STALE, ex=CACHE_TTL_SECONDS)
    except RedisError:
        logger.warning("principal_cache_invalidation_failed")


async def invalidate_membership_cache(redis: Redis, tenant_id: UUID, *user_ids: UUID) -> None:
    """Marks these memberships stale for one TTL, after a role change, a removal or a deletion."""
    try:
        async with redis.pipeline(transaction=False) as pipe:
            for user_id in user_ids:
                pipe.set(_cache_key(user_id, tenant_id), STALE, ex=CACHE_TTL_SECONDS)
            await pipe.execute()
    except RedisError:
        logger.warning("principal_cache_invalidation_failed")


async def _user_principal(request: Request, token: str) -> Principal:
    settings: Settings = request.app.state.settings
    now: datetime = request.app.state.clock()
    try:
        claims = decode_access_token(
            settings.jwt_secret.get_secret_value().encode(), token, now=int(now.timestamp())
        )
    except InvalidTokenError:
        raise unauthenticated() from None
    state = await _cached_membership_state(
        request.app.state.db, request.app.state.redis, claims.sub, claims.tid
    )
    if state is None or state["tv"] != claims.tv:
        raise unauthenticated()
    return Principal(kind="user", tenant_id=claims.tid, user_id=claims.sub, role=state["role"])


async def _api_key_principal(request: Request, raw: str) -> Principal:
    try:
        prefix, secret = parse_api_key(raw)
    except InvalidApiKeyError:
        raise unauthenticated() from None
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    now: datetime = request.app.state.clock()
    peppers = settings.api_key_pepper_bytes()
    async with db.auth_session() as session:
        row = (
            await session.execute(
                select(
                    api_keys.c.id,
                    api_keys.c.tenant_id,
                    api_keys.c.prefix,
                    api_keys.c.secret_hash,
                    api_keys.c.pepper_version,
                    api_keys.c.scopes,
                    api_keys.c.created_by,
                    api_keys.c.expires_at,
                    api_keys.c.revoked_at,
                    api_keys.c.last_used_at,
                    tenants.c.deleted_at,
                )
                .join(tenants, tenants.c.id == api_keys.c.tenant_id)
                .where(api_keys.c.prefix == prefix)
            )
        ).one_or_none()
        if row is None:
            raise unauthenticated()
        result = verify_api_key(raw, row.prefix, row.secret_hash, row.pepper_version, peppers)
        if (
            not result.valid
            or row.revoked_at is not None
            or (row.expires_at is not None and row.expires_at <= now)
            or row.deleted_at is not None
        ):
            raise unauthenticated()
        stale = now - LAST_USED_RESOLUTION
        if row.last_used_at is None or row.last_used_at <= stale:
            # The WHERE keeps concurrent requests from writing the row more than once a minute.
            await session.execute(
                update(api_keys)
                .where(
                    api_keys.c.id == row.id,
                    or_(api_keys.c.last_used_at.is_(None), api_keys.c.last_used_at <= stale),
                )
                .values(last_used_at=now)
            )
        if result.needs_rehash:
            current = max(peppers)
            await session.execute(
                update(api_keys)
                .where(api_keys.c.id == row.id)
                .values(
                    secret_hash=hash_secret(peppers[current], prefix, secret),
                    pepper_version=current,
                )
            )
        await session.commit()
    return Principal(
        kind="api_key",
        tenant_id=row.tenant_id,
        user_id=row.created_by,
        api_key_id=row.id,
        scopes=frozenset(row.scopes),
    )


async def get_principal(request: Request) -> Principal:
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credential:
        raise unauthenticated()
    if credential.startswith(f"{SCHEME}_"):
        return await _api_key_principal(request, credential)
    return await _user_principal(request, credential)


class Authorize:
    """Route permission: minimum role for users, scope for API keys (None refuses keys).

    min_role and scope stay readable on the instance so tests can list route permissions.
    """

    def __init__(self, min_role: str | None = None, scope: str | None = None) -> None:
        if min_role is not None and min_role not in ROLE_RANKS:
            raise ValueError(f"unknown role: {min_role}")
        self.min_role = min_role
        self.scope = scope

    async def __call__(
        self, request: Request, principal: Annotated[Principal, Depends(get_principal)]
    ) -> Principal:
        if principal.kind == "api_key":
            if self.scope is None or self.scope not in principal.scopes:
                raise PermissionDeniedError()
            bucket, key = API_KEY_PRINCIPAL, str(principal.api_key_id)
        else:
            rank = ROLE_RANKS.get(principal.role or "", -1)
            if self.min_role is not None and rank < ROLE_RANKS[self.min_role]:
                raise PermissionDeniedError()
            bucket, key = USER_PRINCIPAL, str(principal.user_id)
        limiter: RateLimiter = request.app.state.rate_limiter
        await limiter.enforce(bucket, key)
        return principal


# Any signed in user, whatever the role; API keys are refused.
CurrentUser = Annotated[Principal, Depends(Authorize())]
