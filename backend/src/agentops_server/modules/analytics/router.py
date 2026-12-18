"""HTTP layer for /analytics: read only aggregations for viewers and read keys."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from agentops_server.modules.analytics import service
from agentops_server.modules.analytics.schemas import AnalyticsQuery, TimeseriesQuery
from agentops_server.modules.context import Ctx
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
Filters = Annotated[AnalyticsQuery, Query()]

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/overview")
async def overview(query: Filters, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.overview(ctx, principal, query)}


@router.get("/timeseries")
async def timeseries(
    query: Annotated[TimeseriesQuery, Query()], principal: Viewer, ctx: Ctx
) -> dict[str, Any]:
    return {"data": await service.timeseries(ctx, principal, query)}


@router.get("/costs")
async def costs(query: Filters, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.costs(ctx, principal, query)}


@router.get("/latency")
async def latency(query: Filters, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.latency(ctx, principal, query)}


@router.get("/llm")
async def llm(query: Filters, principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.llm(ctx, principal, query)}
