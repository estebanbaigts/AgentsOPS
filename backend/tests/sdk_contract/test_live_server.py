"""The SDK against a real uvicorn server: real sockets, the real body limit, the exit hook."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from agentops_server.core.clock import utc_now
from agentops_server.core.config import Settings
from agentops_server.db.database import Database
from agentops_server.modules.executions.reaper import reap_abandoned
from tests.conftest import BACKEND_DIR
from tests.executions.conftest import EXECUTIONS, get
from tests.sdk_contract.conftest import SDK_SRC, load_sdk
from tests.sdk_contract.test_ingest_contract import _read_back, _record
from tests.tenants.conftest import Member

# Well formed, so the SDK sends it, but unknown to the server.
UNKNOWN_KEY = "aok_" + "unknown0_" + "0" * 64


@dataclass(frozen=True)
class Server:
    url: str
    log: Path

    def assert_not_logged(self, key: str) -> None:
        assert key not in self.log.read_text(errors="replace")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _server_env(settings: Settings) -> dict[str, str]:
    peppers = {str(v): p.get_secret_value() for v, p in settings.api_key_peppers.items()}
    return {
        **os.environ,
        "AGENTOPS_DATABASE_URL": settings.database_url.get_secret_value(),
        "AGENTOPS_DATABASE_AUTH_URL": settings.database_auth_url.get_secret_value(),
        "AGENTOPS_REDIS_URL": settings.redis_url.get_secret_value(),
        "AGENTOPS_JWT_SECRET": settings.jwt_secret.get_secret_value(),
        # The same peppers and master key as the in process app, so both read the same rows.
        "AGENTOPS_API_KEY_PEPPERS": json.dumps(peppers),
        "AGENTOPS_MASTER_KEY": settings.master_key.get_secret_value(),
        "AGENTOPS_MASTER_KEY_ID": settings.master_key_id,
    }


@pytest.fixture(scope="module")
def live_server(
    test_settings: Settings, migrated: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Server]:
    port = _free_port()
    log = tmp_path_factory.mktemp("live") / "server.log"
    serve = (
        "import uvicorn; uvicorn.run('agentops_server.main:create_app',"
        f" factory=True, host='127.0.0.1', port={port})"
    )
    command = [sys.executable, "-c", serve]
    with log.open("wb") as out:
        process = subprocess.Popen(  # noqa: S603
            command,
            cwd=BACKEND_DIR,
            env=_server_env(test_settings),
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            if process.poll() is not None:
                pytest.fail(f"uvicorn exited: {log.read_text()[-2000:]}")
            try:
                if httpx.get(f"{url}/api/v1/readyz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"uvicorn not ready: {log.read_text()[-2000:]}")
            time.sleep(0.1)
        yield Server(url, log)
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _key(headers: dict[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


async def _execution(client: AsyncClient, owner: Member, trace_id: str) -> dict[str, Any]:
    listed = await client.get(EXECUTIONS, headers=owner.headers)
    return next(e for e in listed.json()["data"] if e["trace_id"] == trace_id)


async def _span_names(client: AsyncClient, owner: Member, execution_id: str) -> list[str]:
    names: list[str] = []
    cursor = None
    while True:
        params = f"?cursor={cursor}" if cursor else ""
        page = (await get(client, owner.headers, f"{execution_id}/events{params}")).json()
        names += [s["name"] for s in page["data"]]
        cursor = page["meta"]["next_cursor"]
        if not cursor:
            return names


async def test_sdk_sends_to_a_live_server(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], live_server: Server
) -> None:
    sdk = load_sdk("agentops")
    key = _key(ingest_key)
    sdk_client = sdk.AgentOps(api_key=key, endpoint=live_server.url, flush_interval=0.2)
    traces = _record(sdk_client)
    with sdk_client.trace(agent_name="bulk") as bulk:
        for i in range(150):  # past the 100 item cut, so the execution item is repeated
            bulk.log_event("custom", f"event {i}")
        for i in range(8):  # about 1.6 MB in all, past the server's 1 MiB body limit
            with bulk.span(f"big {i}", input="x" * 200_000):
                pass
    assert await asyncio.to_thread(sdk_client.flush, 30)
    await asyncio.to_thread(sdk_client.shutdown)

    stats = sdk_client.stats()
    assert stats["sent"] > 0
    assert (stats["rejected"], stats["dropped"], stats["retried"]) == (0, 0, 0)
    await _read_back(client, owner, traces)
    nightly = await _execution(client, owner, traces[0])
    assert float(nightly["cost_usd"]) == pytest.approx(0.012346)
    execution = await _execution(client, owner, bulk.trace_id)
    assert execution["status"] == "COMPLETED"
    names = await _span_names(client, owner, execution["id"])
    assert len(names) == 158
    assert {f"big {i}" for i in range(8)} <= set(names)
    live_server.assert_not_logged(key)
    # The byte cut keeps every request under the real body limit: no 413 split was needed.
    assert '"status": 413' not in live_server.log.read_text()
    assert '"status": 200' in live_server.log.read_text()


async def test_a_process_that_exits_without_flush_still_sends(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str], live_server: Server
) -> None:
    key = _key(ingest_key)
    code = (
        "from agentops import AgentOps\n"
        f"client = AgentOps(endpoint={live_server.url!r}, flush_interval=3600)\n"
        "with client.trace(agent_name='exits') as trace:\n"
        "    print(trace.trace_id)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(SDK_SRC), "AGENTOPS_API_KEY": key}
    started = time.monotonic()
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert time.monotonic() - started < 15
    execution = await _execution(client, owner, result.stdout.strip())
    assert execution["status"] == "COMPLETED"
    live_server.assert_not_logged(key)


async def test_the_reaper_closes_the_trace_of_a_crashed_process(
    client: AsyncClient,
    owner: Member,
    ingest_key: dict[str, str],
    live_server: Server,
    database: Database,
) -> None:
    code = (
        "import os\n"
        "from agentops import AgentOps\n"
        f"client = AgentOps(endpoint={live_server.url!r})\n"
        "trace = client.trace(agent_name='crashes')\n"
        "trace.__enter__()\n"
        "with trace.span('work'):\n"
        "    print(trace.trace_id, client.flush(10), flush=True)\n"
        "    os._exit(3)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(SDK_SRC), "AGENTOPS_API_KEY": _key(ingest_key)}
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 3, result.stderr
    trace_id, flushed = result.stdout.split()
    assert flushed == "True"
    assert (await _execution(client, owner, trace_id))["status"] == "RUNNING"

    assert await reap_abandoned(database, utc_now() + timedelta(minutes=31), 30) == 1
    execution = await _execution(client, owner, trace_id)
    assert (execution["status"], execution["error_type"]) == ("FAILED", "abandoned")


async def test_an_unknown_key_stops_sending(live_server: Server) -> None:
    sdk = load_sdk("agentops")
    sdk_client = sdk.AgentOps(api_key=UNKNOWN_KEY, endpoint=live_server.url, flush_interval=0.2)
    with sdk_client.trace(agent_name="nobody"):
        pass
    assert await asyncio.to_thread(sdk_client.flush, 30)
    with sdk_client.trace(agent_name="nobody"):
        pass
    assert await asyncio.to_thread(sdk_client.flush, 30)
    await asyncio.to_thread(sdk_client.shutdown)

    stats = sdk_client.stats()
    assert stats["sent"] == 0
    assert stats["retried"] == 0
    assert stats["dropped"] == 4
    live_server.assert_not_logged(UNKNOWN_KEY)
