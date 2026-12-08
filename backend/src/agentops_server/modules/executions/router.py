"""HTTP layer for /executions and /ingest: viewers and read keys read, members and ingest keys
write, admins delete."""

from datetime import timedelta
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from agentops_server.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, Cursor, page
from agentops_server.core.text import PRINTABLE
from agentops_server.modules.agents.router import Model, Provider
from agentops_server.modules.context import Ctx
from agentops_server.modules.executions import ingest, service
from agentops_server.modules.executions.schemas import (
    Batch,
    Completion,
    ExecutionCreate,
    Timestamp,
)
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
Writer = Annotated[Principal, Depends(Authorize(min_role="member", scope="ingest"))]
Member = Annotated[Principal, Depends(Authorize(min_role="member"))]
Admin = Annotated[Principal, Depends(Authorize(min_role="admin"))]

MAX_RANGE: Final = timedelta(days=366)
MAX_SORT_RANGE: Final = timedelta(days=90)
# A span holds up to five 256 KiB fields, so a page stays near 25 MiB at most.
MAX_EVENTS: Final = 20


class ExecutionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    limit: int = Field(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: Annotated[str, StringConstraints(max_length=256)] | None = None
    agent_id: UUID | None = None
    status: Literal["PENDING", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"] | None = None
    origin: Literal["sdk", "runtime", "demo"] | None = None
    provider: Provider | None = None
    model: Model | None = None
    from_: Timestamp | None = Field(None, alias="from")
    to: Timestamp | None = None
    min_duration_ms: int | None = Field(None, ge=0, le=2**31 - 1)
    has_error: bool | None = None
    # JSON object text, matched by jsonb containment.
    metadata: Annotated[str, StringConstraints(max_length=2000)] | None = None
    q: Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=PRINTABLE)] | None = (
        None
    )
    sort: Literal["created_at", "duration_ms", "cost_usd"] = "created_at"

    @model_validator(mode="after")
    def _window(self) -> Self:
        if self.from_ and self.to and self.to <= self.from_:
            raise ValueError("to must be after from")
        bounded = self.from_ and self.to and self.to - self.from_ <= MAX_SORT_RANGE
        if self.sort != "created_at" and not bounded:
            raise ValueError("sorting by duration or cost needs from and to within 90 days")
        if self.from_ and self.to and self.to - self.from_ > MAX_RANGE:
            raise ValueError("from and to must be at most 366 days apart")
        return self


router = APIRouter(tags=["executions"])


def _for_writer(principal: Principal, item: dict[str, Any]) -> dict[str, Any]:
    """A trace_id is no secret, so a write must not let an ingest key read the execution."""
    if principal.kind == "api_key" and "read" not in principal.scopes:
        return {key: item[key] for key in ("id", "trace_id", "status")}
    return item


@router.post("/executions", status_code=201)
async def create_execution(
    body: ExecutionCreate, principal: Writer, ctx: Ctx, response: Response
) -> dict[str, Any]:
    item, created = await service.create(ctx, principal, body)
    if created:
        return {"data": item}
    response.status_code = 200
    return {"data": _for_writer(principal, item)}


@router.get("/executions")
async def list_executions(
    query: Annotated[ExecutionQuery, Query()], principal: Viewer, ctx: Ctx
) -> dict[str, Any]:
    items, next_cursor = await service.list_executions(ctx, principal, query)
    return page(items, next_cursor, query.limit)


@router.get("/executions/{execution_id}")
async def get_execution(execution_id: UUID, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.get(ctx, principal, execution_id)}


@router.get("/executions/{execution_id}/events")
async def list_events(
    execution_id: UUID,
    principal: Viewer,
    ctx: Ctx,
    limit: Annotated[int, Query(ge=1, le=MAX_EVENTS)] = MAX_EVENTS,
    cursor: Cursor = None,
) -> dict[str, Any]:
    items, next_cursor = await service.events(ctx, principal, execution_id, limit, cursor)
    return page(items, next_cursor, limit)


@router.get("/executions/{execution_id}/trace")
async def get_trace(execution_id: UUID, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    execution, items = await service.tree_spans(ctx, principal, execution_id)
    return {
        "data": {
            "execution_id": execution["id"],
            "trace_id": execution["trace_id"],
            "status": execution["status"],
            "totals": service.kind_totals(items),
            "spans": service.span_tree(items),
        }
    }


@router.post("/executions/{execution_id}/events")
async def add_events(
    execution_id: UUID, body: Batch, principal: Writer, ctx: Ctx
) -> dict[str, Any]:
    return await ingest.add_events(ctx, principal, execution_id, body.items)


@router.post("/executions/{execution_id}/complete")
async def complete_execution(
    execution_id: UUID, body: Completion, principal: Writer, ctx: Ctx
) -> dict[str, Any]:
    return {
        "data": _for_writer(principal, await service.complete(ctx, principal, execution_id, body))
    }


@router.post("/executions/{execution_id}/cancel")
async def cancel_execution(execution_id: UUID, principal: Member, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.cancel(ctx, principal, execution_id)}


@router.delete("/executions/{execution_id}", status_code=204)
async def delete_execution(execution_id: UUID, principal: Admin, ctx: Ctx) -> None:
    await service.delete_execution(ctx, principal, execution_id)


@router.post("/ingest")
async def ingest_batch(body: Batch, principal: Writer, ctx: Ctx) -> dict[str, Any]:
    return await ingest.ingest(ctx, principal, body.items)
