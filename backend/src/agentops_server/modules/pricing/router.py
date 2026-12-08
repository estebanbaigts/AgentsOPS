"""HTTP layer for /model-prices: global reference data, read only for viewers and read keys."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from agentops_server.core.pagination import DEFAULT_LIMIT, Limit, page
from agentops_server.modules.agents.router import Model, Provider
from agentops_server.modules.context import Ctx
from agentops_server.modules.pricing import service
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
# Longer than the shared cursor: it carries a model name of up to 128 characters.
Cursor = Annotated[str | None, Query(max_length=2048)]

router = APIRouter(prefix="/model-prices", tags=["model-prices"])


@router.get("")
async def list_model_prices(
    principal: Viewer,
    ctx: Ctx,
    *,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    provider: Annotated[Provider | None, Query()] = None,
    model: Annotated[Model | None, Query()] = None,
) -> dict[str, Any]:
    items, next_cursor = await service.list_prices(
        ctx, principal, limit=limit, cursor=cursor, provider=provider, model=model
    )
    return page(items, next_cursor, limit)
