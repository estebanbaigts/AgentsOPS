"""Every route declares exactly one Authorize dependency, unless it is explicitly public."""

from collections.abc import Iterator

from fastapi import FastAPI, WebSocket
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIWebSocketRoute, iter_route_contexts
from starlette.routing import Route

from agentops_server.main import create_app
from agentops_server.security.principal import Authorize
from tests.conftest import offline_settings

type Endpoint = tuple[str, str]

PUBLIC: set[Endpoint] = {
    ("GET", "/api/v1/healthz"),
    ("GET", "/api/v1/readyz"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("GET", "/api/v1/openapi.json"),
    ("GET", "/api/v1/docs"),
    ("GET", "/docs/oauth2-redirect"),
}

# (min_role, scope) per route: an accidental downgrade fails here.
EXPECTED: dict[Endpoint, tuple[str | None, str | None]] = {
    ("POST", "/api/v1/auth/logout"): (None, None),
    ("POST", "/api/v1/auth/logout-all"): (None, None),
    ("POST", "/api/v1/auth/change-password"): (None, None),
    ("POST", "/api/v1/auth/switch-tenant"): (None, None),
    ("GET", "/api/v1/auth/me"): (None, None),
    ("POST", "/api/v1/api-keys"): ("admin", None),
    ("GET", "/api/v1/api-keys"): ("admin", None),
    ("DELETE", "/api/v1/api-keys/{key_id}"): ("admin", None),
    ("GET", "/api/v1/tenant"): ("viewer", "read"),
    ("PATCH", "/api/v1/tenant"): ("admin", None),
    ("DELETE", "/api/v1/tenant"): ("owner", None),
    ("GET", "/api/v1/tenant/members"): ("admin", None),
    ("PATCH", "/api/v1/tenant/members/{user_id}"): ("admin", None),
    ("DELETE", "/api/v1/tenant/members/{user_id}"): ("admin", None),
    ("POST", "/api/v1/tenant/transfer-ownership"): ("owner", None),
    ("POST", "/api/v1/invitations"): ("admin", None),
    ("GET", "/api/v1/invitations"): ("admin", None),
    ("DELETE", "/api/v1/invitations/{invitation_id}"): ("admin", None),
    ("POST", "/api/v1/invitations/accept"): (None, None),
    ("GET", "/api/v1/audit-logs"): ("admin", None),
    ("POST", "/api/v1/agents"): ("member", None),
    ("GET", "/api/v1/agents"): ("viewer", "read"),
    ("GET", "/api/v1/agents/{agent_id}"): ("viewer", "read"),
    ("PATCH", "/api/v1/agents/{agent_id}"): ("member", None),
    ("POST", "/api/v1/agents/{agent_id}/activate"): ("member", None),
    ("POST", "/api/v1/agents/{agent_id}/deactivate"): ("member", None),
    ("POST", "/api/v1/executions"): ("member", "ingest"),
    ("GET", "/api/v1/executions"): ("viewer", "read"),
    ("GET", "/api/v1/executions/{execution_id}"): ("viewer", "read"),
    ("GET", "/api/v1/executions/{execution_id}/events"): ("viewer", "read"),
    ("GET", "/api/v1/executions/{execution_id}/trace"): ("viewer", "read"),
    ("POST", "/api/v1/executions/{execution_id}/events"): ("member", "ingest"),
    ("POST", "/api/v1/executions/{execution_id}/complete"): ("member", "ingest"),
    ("POST", "/api/v1/executions/{execution_id}/cancel"): ("member", None),
    ("DELETE", "/api/v1/executions/{execution_id}"): ("admin", None),
    ("POST", "/api/v1/ingest"): ("member", "ingest"),
    ("GET", "/api/v1/model-prices"): ("viewer", "read"),
    ("GET", "/api/v1/analytics/overview"): ("viewer", "read"),
    ("GET", "/api/v1/analytics/timeseries"): ("viewer", "read"),
    ("GET", "/api/v1/analytics/costs"): ("viewer", "read"),
    ("GET", "/api/v1/analytics/latency"): ("viewer", "read"),
    ("GET", "/api/v1/analytics/llm"): ("viewer", "read"),
    ("POST", "/api/v1/agents/{agent_id}/workflows"): ("member", None),
    ("GET", "/api/v1/agents/{agent_id}/workflows"): ("viewer", "read"),
    ("GET", "/api/v1/workflows/{workflow_id}"): ("viewer", "read"),
    ("POST", "/api/v1/workflows/{workflow_id}/runs"): ("member", None),
}


def _authorizers(dependant: Dependant) -> Iterator[Authorize]:
    for dependency in dependant.dependencies:
        if isinstance(dependency.call, Authorize):
            yield dependency.call
        yield from _authorizers(dependency)


def _permissions(app: FastAPI) -> dict[Endpoint, list[Authorize]]:
    found: dict[Endpoint, list[Authorize]] = {}
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        # Plain Starlette routes (OpenAPI and docs) and mounts take no FastAPI dependencies.
        dependant: Dependant | None = getattr(context, "dependant", None)
        authorizers = [] if dependant is None else list(_authorizers(dependant))
        if isinstance(route, APIWebSocketRoute):
            methods = {"WS"}
        elif isinstance(route, Route):
            methods = (context.methods or set()) - {"HEAD"}
        else:
            # A mount or any other route type is unchecked, so it fails unless made PUBLIC.
            methods = {type(route).__name__}
        for method in methods:
            found[(method, str(context.path))] = authorizers
    return found


def _wrong(found: dict[Endpoint, list[Authorize]]) -> set[Endpoint]:
    return {
        endpoint
        for endpoint, authorizers in found.items()
        if len(authorizers) != (0 if endpoint in PUBLIC else 1)
    }


def _table(found: dict[Endpoint, list[Authorize]]) -> str:
    lines = [f"{'method':<8}{'path':<45}{'min_role':<10}scope"]
    for (method, path), authorizers in sorted(found.items(), key=lambda item: item[0][::-1]):
        if not authorizers:
            lines.append(f"{method:<8}{path:<45}PUBLIC")
        for authorizer in authorizers:
            role, scope = str(authorizer.min_role), str(authorizer.scope)
            lines.append(f"{method:<8}{path:<45}{role:<10}{scope}")
    return "\n".join(lines)


def test_every_route_has_exactly_one_permission() -> None:
    found = _permissions(create_app(offline_settings()))
    wrong = _wrong(found)
    assert not wrong, f"{sorted(wrong)}\n{_table(found)}"
    assert found.keys() >= PUBLIC, _table(found)


def test_route_permissions_are_pinned() -> None:
    found = _permissions(create_app(offline_settings()))
    actual = {
        endpoint: (authorizers[0].min_role, authorizers[0].scope)
        for endpoint, authorizers in found.items()
        if authorizers
    }
    assert actual == EXPECTED, _table(found)


def test_websockets_and_mounts_fail_closed() -> None:
    app = create_app(offline_settings())

    @app.websocket("/api/v1/stream")
    async def stream(websocket: WebSocket) -> None:
        await websocket.close()

    sub = FastAPI()

    @sub.get("/secrets")
    async def secrets() -> dict[str, str]:
        return {}

    app.mount("/api/v1/admin", sub)
    assert {("WS", "/api/v1/stream"), ("Mount", "/api/v1/admin")} <= _wrong(_permissions(app))
