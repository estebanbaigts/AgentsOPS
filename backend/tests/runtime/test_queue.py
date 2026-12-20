"""The run producer: built lazily, JSON only, closed at shutdown, and no Celery at API startup."""

import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest
from pydantic import SecretStr

from agentops_server.main import create_app
from agentops_server.modules.runtime.queue import (
    RUN_WORKFLOW,
    build_producer,
    close_producer,
    enqueue,
    get_producer,
)
from tests.conftest import BACKEND_DIR, offline_settings
from tests.runtime.runs import BROKER

STARTUP = """
import sys
from agentops_server.main import create_app
from tests.conftest import offline_settings

create_app(offline_settings())
loaded = sorted(m for m in sys.modules if m == "celery" or m.startswith(("celery.", "kombu")))
print(loaded)
"""


def test_api_startup_imports_no_celery() -> None:
    result = subprocess.run(  # noqa: S603  a fixed script run by this interpreter
        [sys.executable, "-c", STARTUP],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_producer_is_built_once_and_closed() -> None:
    state = SimpleNamespace()
    settings = offline_settings(celery_broker_url=SecretStr(BROKER))
    producer = get_producer(state, settings)
    assert get_producer(state, settings) is producer
    conf = producer.conf
    assert conf.broker_url == BROKER
    assert (conf.task_serializer, list(conf.accept_content)) == ("json", ["json"])
    assert conf.result_backend is None
    close_producer(state)
    assert state.run_producer is None
    close_producer(state)


def test_producer_needs_a_broker() -> None:
    with pytest.raises(RuntimeError, match="AGENTOPS_CELERY_BROKER_URL"):
        build_producer(offline_settings())


async def test_enqueue_sends_ids_and_time_limit() -> None:
    sent: list[tuple[str, list[str], int]] = []

    class Recorder:
        def send_task(self, name: str, *, args: list[str], time_limit: int) -> None:
            sent.append((name, args, time_limit))

    tenant, execution = UUID(int=1), UUID(int=2)
    await enqueue(Recorder(), tenant, execution, 45)
    assert sent == [(RUN_WORKFLOW, [str(tenant), str(execution)], 75)]


async def test_shutdown_closes_a_built_producer() -> None:
    closed: list[bool] = []

    class Producer:
        def close(self) -> None:
            closed.append(True)

    app = create_app(offline_settings())
    async with app.router.lifespan_context(app):
        app.state.run_producer = Producer()
    assert closed == [True]
    async with app.router.lifespan_context(app):
        pass
    assert closed == [True]
