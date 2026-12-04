"""No credential reaches the logs during a full register, login, refresh and API key flow."""

import io
import json
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from agentops_server.core.logging import configure_logging
from tests.conftest import PASSWORD, REFRESH_HEADERS, bearer, post_with_cookie


@pytest.fixture
def log_stream(app: FastAPI) -> Iterator[io.StringIO]:
    # After create_app, which configures logging for stdout.
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    yield stream
    configure_logging("INFO")


async def test_flow_logs_hold_no_secret(client: AsyncClient, log_stream: io.StringIO) -> None:
    secrets: list[str] = [PASSWORD]
    register = await client.post(
        "/api/v1/auth/register",
        json={"email": "owner@example.com", "password": PASSWORD, "tenant_name": "Acme"},
    )
    secrets += [register.json()["data"]["access_token"], register.cookies["agentops_refresh"]]

    wrong = "a wrong password value"
    secrets.append(wrong)
    failed = await client.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": wrong}
    )
    assert failed.status_code == 401

    login = await client.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
    )
    access, refresh_token = login.json()["data"]["access_token"], login.cookies["agentops_refresh"]
    secrets += [access, refresh_token]

    refreshed = await post_with_cookie(
        client, "/api/v1/auth/refresh", refresh_token, REFRESH_HEADERS
    )
    assert refreshed.status_code == 200
    secrets += [refreshed.json()["data"]["access_token"], refreshed.cookies["agentops_refresh"]]
    # A reused token takes the reuse detection path, which logs nothing about it either.
    assert (
        await post_with_cookie(client, "/api/v1/auth/refresh", refresh_token, REFRESH_HEADERS)
    ).status_code == 409

    created = await client.post(
        "/api/v1/api-keys", headers=bearer(access), json={"name": "ci", "scopes": ["read"]}
    )
    key = created.json()["data"]["key"]
    secrets += [key, key.split("_")[2]]
    assert (await client.get("/api/v1/api-keys", headers=bearer(key))).status_code == 403

    output = log_stream.getvalue()
    lines = [json.loads(line) for line in output.splitlines() if line]
    assert any(line.get("path") == "/api/v1/auth/refresh" for line in lines)
    for secret in secrets:
        assert secret not in output
