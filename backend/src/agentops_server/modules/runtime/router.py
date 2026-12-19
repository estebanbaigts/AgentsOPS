"""HTTP layer for workflows: viewers and read keys read, members create new versions."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.core.text import Name
from agentops_server.modules.context import Ctx
from agentops_server.modules.runtime import service
from agentops_server.modules.runtime.definition import WorkflowDefinition
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
Member = Annotated[Principal, Depends(Authorize(min_role="member"))]


class WorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    definition: WorkflowDefinition


router = APIRouter(tags=["workflows"])


@router.post("/agents/{agent_id}/workflows", status_code=201)
async def create_workflow(
    agent_id: UUID, body: WorkflowCreate, principal: Member, ctx: Ctx
) -> dict[str, Any]:
    return {"data": await service.create(ctx, principal, agent_id, body.name, body.definition)}


@router.get("/agents/{agent_id}/workflows")
async def list_workflows(
    agent_id: UUID,
    *,
    principal: Viewer,
    ctx: Ctx,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    name: Annotated[Name | None, Query()] = None,
) -> dict[str, Any]:
    items, next_cursor = await service.list_versions(
        ctx, principal, agent_id, limit=limit, cursor=cursor, name=name
    )
    return page(items, next_cursor, limit)


@router.get("/workflows/{workflow_id}")
async def get_workflow(workflow_id: UUID, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.get(ctx, principal, workflow_id)}
