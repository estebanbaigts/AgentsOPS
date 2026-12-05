"""HTTP layer for /invitations: admins invite, any signed in user accepts; API keys are refused."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, StringConstraints

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.modules.auth.router import RegisterEmail
from agentops_server.modules.context import Ctx
from agentops_server.modules.invitations import service
from agentops_server.security.principal import Authorize, CurrentUser, Principal
from agentops_server.security.rate_limit import ACCEPT_USER, INVITE_TENANT

Admin = Annotated[Principal, Depends(Authorize(min_role="admin"))]


class InvitationCreate(BaseModel):
    email: RegisterEmail
    # Owner is not invitable, and every other role is at most an admin caller's own.
    role: Literal["admin", "member", "viewer"]


class InvitationAccept(BaseModel):
    token: Annotated[str, StringConstraints(min_length=1, max_length=128)]


router = APIRouter(prefix="/invitations", tags=["invitations"])


@router.post("", status_code=202)
async def create_invitation(body: InvitationCreate, principal: Admin, ctx: Ctx) -> dict[str, Any]:
    await ctx.limiter.enforce(INVITE_TENANT, str(principal.tenant_id))
    return {"data": await service.create(ctx, principal, email=body.email, role=body.role)}


@router.get("")
async def list_invitations(
    principal: Admin, ctx: Ctx, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> dict[str, Any]:
    items, next_cursor = await service.list_invitations(ctx, principal, limit=limit, cursor=cursor)
    return page(items, next_cursor, limit)


@router.delete("/{invitation_id}", status_code=204)
async def revoke_invitation(invitation_id: UUID, principal: Admin, ctx: Ctx) -> Response:
    await service.revoke(ctx, principal, invitation_id)
    return Response(status_code=204)


@router.post("/accept")
async def accept_invitation(
    body: InvitationAccept, principal: CurrentUser, ctx: Ctx
) -> dict[str, Any]:
    await ctx.limiter.enforce(ACCEPT_USER, str(principal.user_id))
    return {"data": await service.accept(ctx, principal, body.token)}
