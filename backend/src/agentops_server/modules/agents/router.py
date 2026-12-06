"""HTTP layer for /agents: viewers and read keys list and read, members change."""

from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.core.text import PRINTABLE, Name
from agentops_server.modules.agents import service
from agentops_server.modules.context import Ctx
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
Member = Annotated[Principal, Depends(Authorize(min_role="member"))]

# PRINTABLE with tab, line feed and carriage return allowed.
MULTILINE_PRINTABLE: Final = (
    r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]*$"
)
Description = Annotated[str, StringConstraints(max_length=2000, pattern=MULTILINE_PRINTABLE)]
# Canonical gen_ai.system values such as openai, anthropic or azure.openai.
# Normalised first: pydantic checks the pattern before its own to_lower.
Provider = Annotated[
    str,
    BeforeValidator(lambda value: value.strip().lower() if isinstance(value, str) else value),
    StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$"),
]
Model = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=PRINTABLE)
]
Status = Literal["active", "inactive"]
Source = Literal["ui", "sdk"]


class AgentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    description: Description | None = None
    provider: Provider | None = None
    model: Model | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class AgentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    description: Description | None = None
    provider: Provider | None = None
    model: Model | None = None
    config: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _required_not_null(self) -> Self:
        if any(getattr(self, name) is None for name in self.model_fields_set & {"name", "config"}):
            raise ValueError("name and config must not be null")
        return self


router = APIRouter(prefix="/agents", tags=["agents"])


@router.post("", status_code=201)
async def create_agent(body: AgentCreate, principal: Member, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.create(ctx, principal, body.model_dump())}


@router.get("")
async def list_agents(
    *,
    principal: Viewer,
    ctx: Ctx,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    status: Status | None = None,
    provider: Annotated[Provider | None, Query()] = None,
    source: Source | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=100, pattern=PRINTABLE)] = None,
) -> dict[str, Any]:
    items, next_cursor = await service.list_agents(
        ctx,
        principal,
        limit=limit,
        cursor=cursor,
        filters={"status": status, "provider": provider, "source": source},
        name_prefix=q,
    )
    return page(items, next_cursor, limit)


@router.get("/{agent_id}")
async def get_agent(agent_id: UUID, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.get(ctx, principal, agent_id)}


@router.patch("/{agent_id}")
async def update_agent(
    agent_id: UUID, body: AgentPatch, principal: Member, ctx: Ctx
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    return {"data": await service.patch(ctx, principal, agent_id, changes)}


@router.post("/{agent_id}/activate")
async def activate_agent(agent_id: UUID, principal: Member, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.set_status(ctx, principal, agent_id, "active")}


@router.post("/{agent_id}/deactivate")
async def deactivate_agent(agent_id: UUID, principal: Member, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.set_status(ctx, principal, agent_id, "inactive")}
