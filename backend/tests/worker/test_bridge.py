"""The asyncio bridge: fresh loop, NullPool engines and clients per run, nothing left open.

These tests are sync on purpose: the bridge refuses to run inside a running event loop.
"""

import asyncio
import gc
import json
import logging
import warnings
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from agentops_server.core.clock import utc_now
from agentops_server.core.config import Settings
from agentops_server.core.ids import uuid7
from agentops_server.db.database import Database
from agentops_server.modules.llm.providers import HTTPProvider
from agentops_server.modules.runtime.definition import WorkflowDefinition, stored
from agentops_server.modules.runtime.queue import RUN_WORKFLOW
from agentops_server.worker import bridge
from agentops_server.worker.app import create_celery
from agentops_server.worker.bridge import Resources
from agentops_server.worker.tasks import REAP_ABANDONED, REAP_RUNTIME

pytestmark = pytest.mark.usefixtures("migrated")


@pytest.fixture
def settings(test_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings = test_settings.model_copy(
        update={
            "celery_broker_url": SecretStr("redis://127.0.0.1:1/15"),
            "anthropic_api_key": SecretStr("test-key"),
        }
    )
    monkeypatch.setattr(bridge, "get_settings", lambda: settings)
    return settings


def _sql(url: str, statements: list[tuple[str, dict[str, object]]]) -> None:
    async def main() -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                for statement, params in statements:
                    await connection.execute(text(statement), params)
        finally:
            await engine.dispose()

    asyncio.run(main())


@pytest.fixture
def stale_tenant(migrator_url: str) -> Iterator[str]:
    tenant_id, agent_id = uuid7(), uuid7()
    _sql(
        migrator_url,
        [
            ("INSERT INTO tenants (id, name, slug) VALUES (:id, 'Bee', 'bee')", {"id": tenant_id}),
            (
                "INSERT INTO agents (id, tenant_id, name, source, status, config, created_at,"
                " updated_at) VALUES (:id, :t, 'a', 'sdk', 'active', '{}', now(), now())",
                {"id": agent_id, "t": tenant_id},
            ),
        ],
    )
    yield f"{tenant_id}|{agent_id}"
    _sql(migrator_url, [("TRUNCATE users, audit_logs, tenants CASCADE", {})])


def _add_stale(migrator_url: str, stale_tenant: str) -> None:
    tenant_id, agent_id = stale_tenant.split("|")
    _sql(
        migrator_url,
        [
            (
                "INSERT INTO executions (id, tenant_id, agent_id, trace_id, origin, status,"
                " started_at, last_event_at, created_at)"
                " VALUES (:id, :t, :a, :trace, 'sdk', 'RUNNING', :at, :at, :at)",
                {
                    "id": uuid7(),
                    "t": tenant_id,
                    "a": agent_id,
                    "trace": uuid7().hex,
                    "at": utc_now() - timedelta(hours=2),
                },
            )
        ],
    )


def test_two_tasks_back_to_back(
    settings: Settings, migrator_url: str, stale_tenant: str, caplog: pytest.LogCaptureFixture
) -> None:
    task = create_celery(settings).tasks[REAP_ABANDONED]
    with warnings.catch_warnings(record=True) as caught, caplog.at_level(logging.WARNING):
        warnings.simplefilter("always")
        for _ in range(2):
            _add_stale(migrator_url, stale_tenant)
            assert task.apply().get() == 1
        gc.collect()
    problems = [str(w.message) for w in caught] + [r.getMessage() for r in caplog.records]
    for marker in ("different loop", "nclosed", "never awaited", "destroyed"):
        assert not [p for p in problems if marker in p], problems
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]


def test_llm_registry_is_built_on_request_and_closed(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Resources] = []
    disposed: list[Database] = []
    real_dispose = Database.dispose

    async def spy_dispose(db: Database) -> None:
        disposed.append(db)
        await real_dispose(db)

    monkeypatch.setattr(Database, "dispose", spy_dispose)

    async def work(resources: Resources) -> int:
        seen.append(resources)
        await resources.db.ping()
        return 7

    assert bridge.run(work) == 7
    assert seen[0].llm is None
    assert seen[0].settings is settings
    assert bridge.run(work, llm=True) == 7
    registry = seen[1].llm
    assert registry is not None
    provider = registry["anthropic"]
    assert isinstance(provider, HTTPProvider)
    assert provider._client.is_closed
    assert disposed == [seen[0].db, seen[1].db]
    for db in disposed:
        assert isinstance(db.app_engine.pool, NullPool)
        assert isinstance(db.auth_engine.pool, NullPool)


def _pending_run(migrator_url: str, stale_tenant: str, created_at: datetime) -> str:
    tenant_id, agent_id = stale_tenant.split("|")
    workflow_id, execution_id = uuid7(), uuid7()
    body = WorkflowDefinition.model_validate(
        {
            "steps": [
                {
                    "id": "plan",
                    "type": "llm",
                    "provider": "mock",
                    "model": "mock-small",
                    "prompt_template": "hello",
                }
            ]
        }
    )
    _sql(
        migrator_url,
        [
            (
                "INSERT INTO workflows (id, tenant_id, agent_id, name, version, definition)"
                " VALUES (:id, :t, :a, 'w', 1, CAST(:d AS jsonb))",
                {"id": workflow_id, "t": tenant_id, "a": agent_id, "d": json.dumps(stored(body))},
            ),
            (
                "INSERT INTO executions (id, tenant_id, agent_id, workflow_id, trace_id, origin,"
                " status, last_event_at, created_at)"
                " VALUES (:id, :t, :a, :w, :trace, 'runtime', 'PENDING', :at, :at)",
                {
                    "id": execution_id,
                    "t": tenant_id,
                    "a": agent_id,
                    "w": workflow_id,
                    "trace": uuid7().hex,
                    "at": created_at,
                },
            ),
        ],
    )
    return f"{tenant_id}|{execution_id}"


def test_run_workflow_task_end_to_end(
    settings: Settings, migrator_url: str, stale_tenant: str
) -> None:
    tenant_id, execution_id = _pending_run(migrator_url, stale_tenant, utc_now()).split("|")
    task = create_celery(settings).tasks[RUN_WORKFLOW]
    assert task.apply(args=[tenant_id, execution_id]).get() == "COMPLETED"
    # A redelivered message finds the run already started and does nothing.
    assert task.apply(args=[tenant_id, execution_id]).get() is None


def test_reap_runtime_task_sends_with_its_own_app(
    settings: Settings, migrator_url: str, stale_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = utc_now() - timedelta(minutes=10)
    tenant_id, execution_id = _pending_run(migrator_url, stale_tenant, old).split("|")
    app = create_celery(settings)
    sent: list[tuple[str, list[str], int]] = []
    monkeypatch.setattr(
        app, "send_task", lambda name, args, time_limit: sent.append((name, args, time_limit))
    )
    assert app.tasks[REAP_RUNTIME].apply().get() == [1, 0]
    assert sent == [(RUN_WORKFLOW, [tenant_id, execution_id], 150)]
