"""An owner, ingest and read keys, and helpers that drive executions through the HTTP API."""

import os
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.agents.conftest import api_key
from tests.tenants.conftest import Member, add_member, owner  # noqa: F401

EXECUTIONS = "/api/v1/executions"
INGEST = "/api/v1/ingest"
SECRET = "sk-ant-api03-FAKEfakeFAKEfake0123456789"
T0 = "2026-12-03T10:15:00Z"
T1 = "2026-12-03T10:15:01.500000Z"
T2 = "2026-12-03T10:15:04Z"


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


@pytest.fixture
async def ingest_key(client: AsyncClient, owner: Member) -> dict[str, str]:  # noqa: F811
    return await api_key(client, owner, ["ingest"])


@pytest.fixture
async def read_key(client: AsyncClient, owner: Member) -> dict[str, str]:  # noqa: F811
    return await api_key(client, owner, ["read"])


def trace_id() -> str:
    return os.urandom(16).hex()


def span_id() -> str:
    return os.urandom(8).hex()


async def start(
    client: AsyncClient, headers: dict[str, str], expected: int = 201, **fields: Any
) -> dict[str, Any]:
    agent = {} if "agent_id" in fields else {"agent_name": "research-agent"}
    body = {**agent, "trace_id": trace_id(), **fields}
    response = await client.post(EXECUTIONS, headers=headers, json=body)
    assert response.status_code == expected, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def span(trace: str | None, sid: str, phase: str = "complete", **fields: Any) -> dict[str, Any]:
    times = {
        "start": {"start_time": T0},
        "end": {"end_time": T1},
        "point": {"start_time": T0},
        "complete": {"start_time": T0, "end_time": T1},
    }[phase]
    item = {"type": "span", "span_id": sid, "kind": "custom", "name": "step", "phase": phase}
    if trace is not None:
        item["trace_id"] = trace
    return item | times | fields


async def ingest(client: AsyncClient, headers: dict[str, str], items: list[Any]) -> dict[str, Any]:
    response = await client.post(INGEST, headers=headers, json={"items": items})
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


async def get(client: AsyncClient, headers: dict[str, str], path: str) -> Response:
    return await client.get(f"{EXECUTIONS}/{path}", headers=headers)


async def spans_by_id(client: AsyncClient, headers: dict[str, str], execution_id: str) -> Any:
    response = await get(client, headers, f"{execution_id}/events")
    assert response.status_code == 200, response.text
    return {item["span_id"]: item for item in response.json()["data"]}


async def stored_blobs(admin: AsyncConnection) -> bytes:
    """Every encrypted column of every execution and span, concatenated."""
    rows = (
        await admin.execute(
            text(
                "SELECT coalesce(input_enc, '') || coalesce(output_enc, '')"
                " || coalesce(error_message_enc, '') FROM executions"
                " UNION ALL SELECT coalesce(input_enc, '') || coalesce(output_enc, '')"
                " || coalesce(error_message_enc, '') || coalesce(stack_trace_enc, '') FROM spans"
            )
        )
    ).scalars()
    blob = b"".join(rows)
    await admin.rollback()
    return blob
