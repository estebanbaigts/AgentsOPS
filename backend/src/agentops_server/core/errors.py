"""Domain errors and their RFC 7807 problem+json rendering.

Error responses never echo request payloads: validation errors drop the
offending input, and unexpected exceptions become a generic 500.
"""

from typing import Any, cast

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_CONTENT_TYPE = "application/problem+json"
ERROR_TYPE_BASE = "https://agentops.dev/errors/"

logger = structlog.get_logger(__name__)


class AppError(Exception):
    """Base class for errors that map to a problem response."""

    status: int = 500
    code: str = "internal"
    title: str = "Internal server error"

    def __init__(self, detail: str | None = None, *, headers: dict[str, str] | None = None):
        super().__init__(detail or self.title)
        self.detail = detail
        self.headers = headers


class NotFoundError(AppError):
    status, code, title = 404, "not_found", "Resource not found"


class ConflictError(AppError):
    status, code, title = 409, "conflict", "Conflict"


class PermissionDeniedError(AppError):
    status, code, title = 403, "forbidden", "Permission denied"


class AuthenticationError(AppError):
    status, code, title = 401, "unauthenticated", "Authentication required"


class PayloadTooLargeError(AppError):
    status, code, title = 413, "payload_too_large", "Payload too large"


class ValidationFailedError(AppError):
    status, code, title = 422, "validation", "Validation failed"


class RateLimitedError(AppError):
    status, code, title = 429, "rate_limited", "Too many requests"


class ServiceUnavailableError(AppError):
    status, code, title = 503, "service_unavailable", "Service unavailable"


def problem(
    request: Request,
    *,
    status: int,
    code: str,
    title: str,
    detail: str | None = None,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": ERROR_TYPE_BASE + code,
        "title": title,
        "status": status,
        "instance": request.url.path,
        "request_id": getattr(request.state, "request_id", None),
    }
    if detail:
        body["detail"] = detail
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status, media_type=PROBLEM_CONTENT_TYPE, headers=headers)


def safe_loc(error: Any) -> list[Any]:
    """An unknown key ends its own error's location, and the client chose that key."""
    loc = list(error.get("loc", ()))
    return loc[:-1] if error.get("type") == "extra_forbidden" else loc


def _safe_validation_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    # Keep only location and message: pydantic's input, ctx and url can contain secrets.
    return [{"loc": safe_loc(err), "msg": err.get("msg", "")} for err in exc.errors()]


def app_error_response(request: Request, exc: AppError) -> JSONResponse:
    return problem(
        request,
        status=exc.status,
        code=exc.code,
        title=exc.title,
        detail=exc.detail,
        headers=exc.headers,
    )


async def _app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    return app_error_response(request, cast(AppError, exc))


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    return problem(
        request,
        status=422,
        code="validation",
        title="Validation failed",
        extra={"errors": _safe_validation_errors(cast(RequestValidationError, exc))},
    )


async def _http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(StarletteHTTPException, exc)
    code = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large"}.get(
        exc.status_code, "http_error"
    )
    title = exc.detail if isinstance(exc.detail, str) else "HTTP error"
    return problem(request, status=exc.status_code, code=code, title=title)


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled_error", path=request.url.path)
    return problem(request, status=500, code="internal", title="Internal server error")


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
