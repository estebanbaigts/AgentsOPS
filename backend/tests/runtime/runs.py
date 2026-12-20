"""Helpers for runs: a fake broker producer, a scripted provider and HTTP shortcuts."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any
from uuid import UUID

from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from agentops_server.core.config import Settings
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.modules.llm.errors import LLMError
from agentops_server.modules.llm.mock import MockProvider
from agentops_server.modules.llm.registry import Registry
from agentops_server.modules.llm.types import LLMRequest, LLMResponse
from agentops_server.modules.runtime.runner import run_execution
from tests.agents.conftest import create_agent
from tests.runtime.definitions import definition
from tests.tenants.conftest import Member

API = "/api/v1"
BROKER = "redis://127.0.0.1:1/0"


class FakeProducer:
    """Stands in for the Celery producer; on_send runs on the test loop before recording."""

    def __init__(self, loop: asyncio.AbstractEventLoop, fail: Exception | None = None) -> None:
        self.loop = loop
        self.fail = fail
        self.sent: list[tuple[str, list[str], int]] = []
        self.on_send: Callable[[list[str]], Coroutine[Any, Any, None]] | None = None

    def send_task(self, name: str, *, args: list[str], time_limit: int) -> None:
        if self.on_send is not None:
            asyncio.run_coroutine_threadsafe(self.on_send(args), self.loop).result(5)
        if self.fail is not None:
            raise self.fail
        self.sent.append((name, args, time_limit))

    def close(self) -> None:
        """The real producer closes its broker pool."""


type Outcome = str | LLMError | Callable[[LLMRequest], Awaitable[LLMResponse]]


class ScriptedProvider:
    """Registered as mock, so the default allowlist and the mock prices apply."""

    name = "mock"

    def __init__(self, *outcomes: Outcome) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if self.outcomes else "done"
        if isinstance(outcome, LLMError):
            raise outcome
        if callable(outcome):
            return await outcome(request)
        return LLMResponse(
            provider="mock",
            model=request.model,
            text=outcome,
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
            finish_reason="stop",
        )


async def create_workflow(
    client: AsyncClient, caller: Member, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    agent = await create_agent(client, caller, name=f"agent-{uuid7().hex[-8:]}")
    response = await client.post(
        f"{API}/agents/{agent['id']}/workflows",
        headers=caller.headers,
        json={"name": "research", "definition": body or definition()},
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def post_run(
    client: AsyncClient, headers: dict[str, str], workflow_id: str, run_input: Any = None
) -> Response:
    body = None if run_input is None else {"input": run_input}
    return await client.post(f"{API}/workflows/{workflow_id}/runs", headers=headers, json=body)


async def start_run(
    client: AsyncClient, caller: Member, workflow_id: str, run_input: Any = None
) -> dict[str, Any]:
    response = await post_run(client, caller.headers, workflow_id, run_input)
    assert response.status_code == 202, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


class Sleeps:
    """Records the requested delays and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


async def run(
    database: Database,
    settings: Settings,
    caller: Member,
    execution_id: str,
    *,
    registry: Registry | None = None,
    sleep: Sleeps | None = None,
) -> str | None:
    return await run_execution(
        database,
        settings,
        registry or {"mock": MockProvider(settings.llm_mock_seed)},
        UUID(caller.tenant_id),
        UUID(execution_id),
        sleep=sleep or Sleeps(),
    )


async def execution_row(admin: AsyncConnection, execution_id: str) -> Any:
    row = (
        await admin.execute(text("SELECT * FROM executions WHERE id = :id"), {"id": execution_id})
    ).one()
    await admin.rollback()
    return row


async def events(client: AsyncClient, caller: Member, execution_id: str) -> list[dict[str, Any]]:
    """Every span of the execution in start order, payloads decrypted."""
    items: list[dict[str, Any]] = []
    cursor = None
    while True:
        params: dict[str, str] = {"cursor": cursor} if cursor else {}
        response = await client.get(
            f"{API}/executions/{execution_id}/events", headers=caller.headers, params=params
        )
        assert response.status_code == 200, response.text
        body = response.json()
        items += body["data"]
        cursor = body["meta"]["next_cursor"]
        if cursor is None:
            return items
