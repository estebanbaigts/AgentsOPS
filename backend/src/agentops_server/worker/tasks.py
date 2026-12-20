"""Thin Celery tasks: IDs and plain scalars in, the same services as the API underneath."""

from typing import Any, Final
from uuid import UUID

from celery import shared_task

from agentops_server.core.clock import utc_now
from agentops_server.modules.executions.reaper import reap_abandoned
from agentops_server.modules.runtime import reaper as runtime_reaper
from agentops_server.modules.runtime.queue import RUN_WORKFLOW
from agentops_server.modules.runtime.runner import run_execution
from agentops_server.worker.bridge import run

REAP_ABANDONED: Final = "agentops.reap_abandoned_executions"
REAP_RUNTIME: Final = "agentops.reap_runtime"


def reap_abandoned_executions() -> int:
    return run(lambda r: reap_abandoned(r.db, utc_now(), r.settings.sdk_stale_timeout_min))


def run_workflow(tenant_id: str, execution_id: str) -> str | None:
    tenant, execution = UUID(tenant_id), UUID(execution_id)
    return run(lambda r: run_execution(r.db, r.settings, r.llm or {}, tenant, execution), llm=True)


def reap_runtime(task: Any) -> list[int]:
    # The bound task's own app sends the messages, so the worker builds no second producer.
    return list(run(lambda r: runtime_reaper.reap_runtime(r.db, utc_now(), task.app)))


reap_abandoned_executions_task = shared_task(name=REAP_ABANDONED)(reap_abandoned_executions)
run_workflow_task = shared_task(name=RUN_WORKFLOW)(run_workflow)
reap_runtime_task = shared_task(name=REAP_RUNTIME, bind=True)(reap_runtime)
