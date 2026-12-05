"""Audit log reads through the app role, whose RLS policy limits them to the caller's tenant."""

from typing import Any

from sqlalchemy import select, tuple_

from agentops_server.core.pagination import decode_cursor, split_page
from agentops_server.db.tables import audit_logs
from agentops_server.modules.context import RequestContext
from agentops_server.security.principal import Principal

_COLUMNS = (
    audit_logs.c.id,
    audit_logs.c.action,
    audit_logs.c.actor_user_id,
    audit_logs.c.actor_api_key_id,
    audit_logs.c.target_type,
    audit_logs.c.target_id,
    audit_logs.c.ip,
    audit_logs.c.user_agent,
    audit_logs.c.details,
    audit_logs.c.created_at,
)


async def list_logs(
    ctx: RequestContext,
    principal: Principal,
    *,
    limit: int,
    cursor: str | None,
    action: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    query = (
        select(*_COLUMNS)
        .where(audit_logs.c.tenant_id == principal.tenant_id)
        .order_by(audit_logs.c.created_at.desc(), audit_logs.c.id.desc())
        .limit(limit + 1)
    )
    if action is not None:
        query = query.where(audit_logs.c.action == action)
    if cursor is not None:
        query = query.where(
            tuple_(audit_logs.c.created_at, audit_logs.c.id) < decode_cursor(cursor)
        )
    async with ctx.db.tenant_session(principal.tenant_id) as session:
        rows = (await session.execute(query)).all()
    return split_page(rows, limit)
