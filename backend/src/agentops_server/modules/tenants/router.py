"""HTTP layer for /tenant: settings, members and ownership of the caller's tenant."""

from decimal import Decimal
from typing import Annotated, Any, Final, Literal, Self, get_args
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)

from agentops_server.core.pagination import DEFAULT_LIMIT, Cursor, Limit, page
from agentops_server.core.text import PRINTABLE, Name
from agentops_server.modules.context import Ctx
from agentops_server.modules.tenants import service
from agentops_server.security.principal import Authorize, Principal

Viewer = Annotated[Principal, Depends(Authorize(min_role="viewer", scope="read"))]
Admin = Annotated[Principal, Depends(Authorize(min_role="admin"))]
Owner = Annotated[Principal, Depends(Authorize(min_role="owner"))]

Role = Literal["owner", "admin", "member", "viewer"]
# shortcut: a fixed list, until Phase 3 moves providers to configuration.
Provider = Literal["mock", "openai", "anthropic"]
KNOWN_PROVIDERS: Final = get_args(Provider)
RedactionKey = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=PRINTABLE)]
RedactionKeys = Annotated[list[RedactionKey], Field(max_length=100)]


class _Patch(BaseModel):
    """Every field optional, but a field that is sent must not be null."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("fields must not be null")
        return self


class RedactionConfig(_Patch):
    denied_keys: RedactionKeys | None = None
    allowed_keys: RedactionKeys | None = None
    redact_emails: StrictBool | None = None
    redact_phones: StrictBool | None = None


class Quotas(_Patch):
    max_concurrent_runs: Annotated[int, Field(strict=True, ge=1, le=1000)] | None = None
    max_tokens_per_day: Annotated[int, Field(strict=True, ge=1, le=10**12)] | None = None
    max_cost_usd_per_day: Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=6)] | None = (
        None
    )


class TenantPatch(_Patch):
    name: Name | None = None
    retention_days: Annotated[int, Field(strict=True, ge=1, le=3650)] | None = None
    redaction_config: RedactionConfig | None = None
    allowed_providers: list[Provider] | None = None
    quotas: Quotas | None = None

    @model_validator(mode="after")
    def _providers_unique(self) -> Self:
        providers = self.allowed_providers or []
        if len(set(providers)) != len(providers):
            raise ValueError("allowed_providers must not repeat")
        return self


class TenantDelete(BaseModel):
    slug: Annotated[str, StringConstraints(max_length=63, pattern=PRINTABLE)]


class MemberPatch(BaseModel):
    role: Role


class OwnershipTransfer(BaseModel):
    user_id: UUID


router = APIRouter(prefix="/tenant", tags=["tenant"])


@router.get("")
async def get_tenant(principal: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.get_tenant(ctx, principal)}


@router.patch("")
async def update_tenant(body: TenantPatch, principal: Admin, ctx: Ctx) -> dict[str, Any]:
    changes = body.model_dump(mode="json", exclude_unset=True)
    return {"data": await service.update_settings(ctx, principal, changes)}


@router.delete("", status_code=202)
async def delete_tenant(body: TenantDelete, principal: Owner, ctx: Ctx) -> Response:
    await service.delete_tenant(ctx, principal, body.slug)
    return Response(status_code=202)


@router.get("/members")
async def list_members(
    principal: Admin, ctx: Ctx, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> dict[str, Any]:
    items, next_cursor = await service.list_members(ctx, principal, limit=limit, cursor=cursor)
    return page(items, next_cursor, limit)


@router.patch("/members/{user_id}")
async def change_member_role(
    user_id: UUID, body: MemberPatch, principal: Admin, ctx: Ctx
) -> dict[str, Any]:
    return {"data": await service.change_role(ctx, principal, user_id, body.role)}


@router.delete("/members/{user_id}", status_code=204)
async def remove_member(user_id: UUID, principal: Admin, ctx: Ctx) -> Response:
    await service.remove_member(ctx, principal, user_id)
    return Response(status_code=204)


@router.post("/transfer-ownership", status_code=204)
async def transfer_ownership(body: OwnershipTransfer, principal: Owner, ctx: Ctx) -> Response:
    await service.transfer_ownership(ctx, principal, body.user_id)
    return Response(status_code=204)
