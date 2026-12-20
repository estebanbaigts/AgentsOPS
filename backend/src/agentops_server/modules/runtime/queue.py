"""Sends run messages by task name, so the API never imports Celery until its first run."""

import asyncio
from typing import Any, Final
from uuid import UUID

from agentops_server.core.config import Settings

RUN_WORKFLOW: Final = "agentops.run_workflow"
# Celery's hard limit is only a backstop behind the runner's own asyncio deadline.
TIME_LIMIT_GRACE_S: Final = 30


def build_producer(settings: Settings) -> Any:
    from celery import Celery  # noqa: PLC0415  imported on first use, never at API startup

    if settings.celery_broker_url is None:
        raise RuntimeError("AGENTOPS_CELERY_BROKER_URL is not set")
    producer = Celery("agentops-producer", set_as_current=False)
    producer.conf.update(
        broker_url=settings.celery_broker_url.get_secret_value(),
        result_backend=None,
        task_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
    )
    return producer


def get_producer(state: Any, settings: Settings) -> Any:
    """Built once per app on the first run and kept on app.state."""
    producer = getattr(state, "run_producer", None)
    if producer is None:
        producer = state.run_producer = build_producer(settings)
    return producer


def close_producer(state: Any) -> None:
    producer = getattr(state, "run_producer", None)
    if producer is not None:
        producer.close()
        state.run_producer = None


async def enqueue(producer: Any, tenant_id: UUID, execution_id: UUID, deadline_s: int) -> None:
    """Only the two ids travel: the input stays encrypted in Postgres."""
    await asyncio.to_thread(
        producer.send_task,
        RUN_WORKFLOW,
        args=[str(tenant_id), str(execution_id)],
        time_limit=deadline_s + TIME_LIMIT_GRACE_S,
    )
