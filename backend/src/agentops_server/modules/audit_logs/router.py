"""HTTP layer for /audit-logs: the caller's tenant only, for admin users."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.core.text import PRINTABLE
from agentops_server.modules.audit_logs import service
from agentops_server.modules.context import Ctx
from agentops_server.security.principal import Authorize, Principal

Admin = Annotated[Principal, Depends(Authorize(min_role="admin"))]
Action = Annotated[str | None, Query(max_length=100, pattern=PRINTABLE)]

router = APIRouter(prefix="/audit-logs", tags=["audit-logs"])


@router.get("")
async def list_audit_logs(
    principal: Admin,
    ctx: Ctx,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    action: Action = None,
) -> dict[str, Any]:
    items, next_cursor = await service.list_logs(
        ctx, principal, limit=limit, cursor=cursor, action=action
    )
    return page(items, next_cursor, limit)
