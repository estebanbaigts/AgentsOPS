"""HTTP layer for /auth: parsing, throttling, the refresh cookie and response shapes."""

from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field, StringConstraints

from agentops_server.core.errors import AuthenticationError, PermissionDeniedError
from agentops_server.core.text import PRINTABLE, Name
from agentops_server.modules.auth import service
from agentops_server.modules.context import Ctx
from agentops_server.security.api_keys import SCHEME
from agentops_server.security.principal import CurrentUser
from agentops_server.security.rate_limit import (
    CHANGE_PASSWORD_USER,
    LOGIN_EMAIL,
    LOGIN_EMAIL_IP,
    LOGIN_IP,
    REFRESH_IP,
    REGISTER_IP,
    email_key,
)
from agentops_server.security.tokens import DEFAULT_ACCESS_TTL_SECONDS

REFRESH_COOKIE: Final = "agentops_refresh"
COOKIE_PATH: Final = "/api/v1/auth"
MAX_EMAIL_CHARS: Final = 254
# Bounds the Argon2 input; the policy itself allows at most 128 characters.
MAX_PASSWORD_CHARS: Final = 1024

LoginEmail = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=MAX_EMAIL_CHARS, pattern=PRINTABLE
    ),
]
_EMAIL_PART: Final = r"[^@\s\x00-\x1f\x7f]+"
RegisterEmail = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        min_length=3,
        max_length=MAX_EMAIL_CHARS,
        pattern=rf"^{_EMAIL_PART}@{_EMAIL_PART}\.{_EMAIL_PART}$",
    ),
]
Password = Annotated[str, Field(max_length=MAX_PASSWORD_CHARS)]


class RegisterIn(BaseModel):
    email: RegisterEmail
    password: Password
    display_name: Name | None = None
    tenant_name: Name


class LoginIn(BaseModel):
    email: LoginEmail
    password: Password
    tenant_id: UUID | None = None


class ChangePasswordIn(BaseModel):
    current_password: Password
    new_password: Password


class SwitchTenantIn(BaseModel):
    tenant_id: UUID


class CsrfError(PermissionDeniedError):
    code, title = "csrf", "Missing client header"


def _clear_cookie_header() -> str:
    response = Response()
    response.delete_cookie(
        REFRESH_COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="strict"
    )
    return response.headers["set-cookie"]


CLEAR_COOKIE: Final = _clear_cookie_header()


def _refuse_api_keys(request: Request) -> None:
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and credential.startswith(f"{SCHEME}_"):
        raise PermissionDeniedError()


router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(_refuse_api_keys)])


def _issue(response: Response, issued: service.IssuedSession) -> dict[str, Any]:
    response.set_cookie(
        REFRESH_COOKIE,
        issued.refresh_token,
        max_age=int(service.REFRESH_TTL.total_seconds()),
        path=COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return {
        "access_token": issued.access_token,
        "token_type": "bearer",
        "expires_in": DEFAULT_ACCESS_TTL_SECONDS,
    }


@router.post("/register", status_code=201)
async def register(body: RegisterIn, response: Response, ctx: Ctx) -> dict[str, Any]:
    await ctx.limiter.enforce(REGISTER_IP, ctx.ip_key)
    issued = await service.register(
        ctx,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        tenant_name=body.tenant_name,
    )
    data = _issue(response, issued)
    return {"data": {**data, "user_id": issued.user_id, "tenant_id": issued.tenant_id}}


@router.post("/login")
async def login(body: LoginIn, response: Response, ctx: Ctx) -> dict[str, Any]:
    # Every bucket is checked before any Argon2 work.
    email_hash = email_key(body.email)
    await ctx.limiter.enforce_all(
        [
            (LOGIN_IP, ctx.ip_key),
            (LOGIN_EMAIL_IP, f"{email_hash}:{ctx.ip_key}"),
            (LOGIN_EMAIL, email_hash),
        ]
    )
    issued = await service.login(
        ctx, email=body.email, password=body.password, tenant_id=body.tenant_id
    )
    return {"data": _issue(response, issued)}


@router.post("/refresh")
async def refresh(
    request: Request,
    response: Response,
    ctx: Ctx,
    x_agentops_client: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    # A custom header forces a CORS preflight, which only the UI origin passes.
    if x_agentops_client != "web":
        raise CsrfError()
    await ctx.limiter.enforce(REFRESH_IP, ctx.ip_key)
    token = request.cookies.get(REFRESH_COOKIE)
    try:
        if not token:
            raise AuthenticationError()
        issued = await service.refresh(ctx, token)
    except AuthenticationError as exc:
        exc.headers = {**(exc.headers or {}), "Set-Cookie": CLEAR_COOKIE}
        raise
    return {"data": _issue(response, issued)}


@router.post("/logout", status_code=204)
async def logout(request: Request, principal: CurrentUser, ctx: Ctx) -> Response:
    await service.logout(ctx, principal, request.cookies.get(REFRESH_COOKIE))
    return Response(status_code=204, headers={"Set-Cookie": CLEAR_COOKIE})


@router.post("/logout-all", status_code=204)
async def logout_all(principal: CurrentUser, ctx: Ctx) -> Response:
    await service.logout_all(ctx, principal)
    return Response(status_code=204, headers={"Set-Cookie": CLEAR_COOKIE})


@router.post("/change-password")
async def change_password(
    body: ChangePasswordIn, response: Response, principal: CurrentUser, ctx: Ctx
) -> dict[str, Any]:
    await ctx.limiter.enforce(CHANGE_PASSWORD_USER, str(principal.user_id))
    issued = await service.change_password(
        ctx,
        principal,
        current_password=body.current_password,
        new_password=body.new_password,
    )
    return {"data": _issue(response, issued)}


@router.post("/switch-tenant")
async def switch_tenant(
    body: SwitchTenantIn, request: Request, response: Response, principal: CurrentUser, ctx: Ctx
) -> dict[str, Any]:
    issued = await service.switch_tenant(
        ctx, principal, body.tenant_id, request.cookies.get(REFRESH_COOKIE)
    )
    return {"data": _issue(response, issued)}


@router.get("/me")
async def me(principal: CurrentUser, ctx: Ctx) -> dict[str, Any]:
    return {"data": await service.me(ctx, principal)}
