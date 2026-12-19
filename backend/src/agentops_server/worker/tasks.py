"""Thin Celery tasks: IDs and plain scalars in, the same services as the API underneath."""

from typing import Final

from celery import shared_task

from agentops_server.core.clock import utc_now
from agentops_server.modules.executions.reaper import reap_abandoned
from agentops_server.worker.bridge import run

REAP_ABANDONED: Final = "agentops.reap_abandoned_executions"


def reap_abandoned_executions() -> int:
    return run(lambda r: reap_abandoned(r.db, utc_now(), r.settings.sdk_stale_timeout_min))


reap_abandoned_executions_task = shared_task(name=REAP_ABANDONED)(reap_abandoned_executions)
