"""Insert-only audit log, written in the same transaction as the change it records.

No RETURNING: agentops_auth may insert audit rows but never read them, so the id
comes from uuid7() and created_at from the caller's clock.
"""

import ipaddress
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from agentops_server.core.ids import uuid7
from agentops_server.db.tables import audit_logs
from agentops_server.security.redaction import redact

MAX_USER_AGENT_CHARS: Final = 512


class AuditAction(StrEnum):
    REGISTER = "auth.register"
    LOGIN_SUCCEEDED = "auth.login.succeeded"
    LOGIN_FAILED = "auth.login.failed"
    REFRESH_REUSE_DETECTED = "auth.refresh.reuse_detected"
    LOGOUT = "auth.logout"
    LOGOUT_ALL = "auth.logout_all"
    PASSWORD_CHANGED = "auth.password.changed"  # noqa: S105
    TENANT_SWITCHED = "auth.tenant.switched"
    API_KEY_CREATED = "api_key.created"
    API_KEY_REVOKED = "api_key.revoked"
    MEMBER_ROLE_CHANGED = "member.role_changed"
    MEMBER_REMOVED = "member.removed"
    TENANT_OWNERSHIP_TRANSFERRED = "tenant.ownership_transferred"
    TENANT_SETTINGS_UPDATED = "tenant.settings_updated"
    TENANT_DELETED = "tenant.deleted"
    INVITATION_CREATED = "invitation.created"
    INVITATION_ACCEPTED = "invitation.accepted"
    INVITATION_REVOKED = "invitation.revoked"
    AGENT_CREATED = "agent.created"
    AGENT_UPDATED = "agent.updated"
    AGENT_ACTIVATED = "agent.activated"
    AGENT_DEACTIVATED = "agent.deactivated"
    EXECUTION_DELETED = "execution.deleted"
    WORKFLOW_CREATED = "workflow.created"


def inet_or_none(ip: str | None) -> str | None:
    # Test clients and unix sockets report hosts that are not addresses; inet would reject them.
    if ip is None:
        return None
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None


async def record(
    db: AsyncConnection | AsyncSession,
    action: AuditAction,
    *,
    created_at: datetime,
    tenant_id: UUID | None,
    actor_user_id: UUID | None = None,
    actor_api_key_id: UUID | None = None,
    target_type: str | None = None,
    target_id: UUID | str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    details: Mapping[str, object] | None = None,
) -> UUID:
    audit_id = uuid7()
    redacted = redact(dict(details or {})).value
    await db.execute(
        insert(audit_logs).values(
            id=audit_id,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            actor_api_key_id=actor_api_key_id,
            action=action.value,
            target_type=target_type,
            target_id=None if target_id is None else str(target_id),
            ip=inet_or_none(ip),
            user_agent=None if user_agent is None else user_agent[:MAX_USER_AGENT_CHARS],
            details=redacted,
            created_at=created_at,
        )
    )
    return audit_id
