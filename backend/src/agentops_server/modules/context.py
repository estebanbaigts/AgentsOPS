"""Per request dependencies handed to services: database, settings, time and client info."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from agentops_server.core.config import Settings
from agentops_server.db.database import Database
from agentops_server.security.audit import AuditAction, record
from agentops_server.security.rate_limit import RateLimiter, ip_key


@dataclass(frozen=True, slots=True)
class RequestContext:
    db: Database
    settings: Settings
    redis: Redis
    limiter: RateLimiter
    now: datetime
    ip: str | None
    user_agent: str | None

    @property
    def ip_key(self) -> str:
        return ip_key(self.ip)

    async def audit(
        self,
        session: AsyncSession,
        action: AuditAction,
        *,
        tenant_id: UUID | None,
        actor_user_id: UUID | None = None,
        actor_api_key_id: UUID | None = None,
        target_type: str | None = None,
        target_id: UUID | str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        await record(
            session,
            action,
            created_at=self.now,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            actor_api_key_id=actor_api_key_id,
            target_type=target_type,
            target_id=target_id,
            ip=self.ip,
            user_agent=self.user_agent,
            details=details,
        )


def request_context(request: Request) -> RequestContext:
    state = request.app.state
    return RequestContext(
        db=state.db,
        settings=state.settings,
        redis=state.redis,
        limiter=state.rate_limiter,
        now=state.clock(),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


Ctx = Annotated[RequestContext, Depends(request_context)]
