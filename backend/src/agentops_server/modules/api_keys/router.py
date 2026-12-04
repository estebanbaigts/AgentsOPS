"""HTTP layer for /api-keys: admin users only, API keys are refused."""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.core.text import Name
from agentops_server.modules.api_keys import service
from agentops_server.modules.context import Ctx
from agentops_server.security.principal import Authorize, Principal

Admin = Annotated[Principal, Depends(Authorize(min_role="admin"))]


class ApiKeyCreate(BaseModel):
    name: Name
    scopes: Annotated[list[service.Scope], Field(min_length=1)]
    expires_at: AwareDatetime | None = None

    @field_validator("scopes")
    @classmethod
    def _no_duplicates(cls, value: list[service.Scope]) -> list[service.Scope]:
        if len(set(value)) != len(value):
            raise ValueError("scopes must not repeat")
        return value

    @field_validator("expires_at")
    @classmethod
    def _within_range_in_utc(cls, value: datetime | None) -> datetime | None:
        try:
            return None if value is None else value.astimezone(UTC)
        except OverflowError:
            raise ValueError("expires_at is out of range") from None


router = APIRouter(prefix="/api-keys", tags=["api-keys"])


@router.post("", status_code=201)
async def create_api_key(body: ApiKeyCreate, principal: Admin, ctx: Ctx) -> dict[str, Any]:
    created = await service.create(
        ctx, principal, name=body.name, scopes=body.scopes, expires_at=body.expires_at
    )
    return {"data": created}


@router.get("")
async def list_api_keys(
    principal: Admin, ctx: Ctx, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> dict[str, Any]:
    items, next_cursor = await service.list_keys(ctx, principal, limit=limit, cursor=cursor)
    return page(items, next_cursor, limit)


@router.delete("/{key_id}", status_code=204)
async def revoke_api_key(key_id: UUID, principal: Admin, ctx: Ctx) -> Response:
    await service.revoke(ctx, principal, key_id)
    return Response(status_code=204)
