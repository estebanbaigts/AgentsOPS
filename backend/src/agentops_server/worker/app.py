"""The Celery app: celery -A agentops_server.worker.app worker (or beat)."""

import logging
from collections.abc import Mapping
from functools import cache
from typing import IO, Any, Final

from celery import Celery, signals
from celery.worker.consumer import consumer

from agentops_server.core.config import Settings, get_settings
from agentops_server.core.logging import configure_logging
from agentops_server.worker import tasks  # noqa: F401  registers the shared tasks
from agentops_server.worker.schedule import BEAT_SCHEDULE

# Celery formats task arguments and results into its task lines from these record args.
_TASK_DATA: Final = frozenset({"args", "kwargs", "return_value"})
# Rejected message lines dump the body and headers after these leading args.
_REJECTED_KEPT: Final = {
    consumer.UNKNOWN_TASK_ERROR: 1,
    consumer.INVALID_TASK_ERROR: 1,
    # A decode error's repr embeds the raw body; exc_info still shows its class and message.
    consumer.MESSAGE_DECODE_ERROR: 0,
    consumer.UNKNOWN_FORMAT: 0,
}


def create_celery(settings: Settings) -> Celery:
    if settings.celery_broker_url is None:
        raise RuntimeError("AGENTOPS_CELERY_BROKER_URL is not set: the worker needs a broker")
    app = Celery("agentops")
    app.conf.update(
        broker_url=settings.celery_broker_url.get_secret_value(),
        result_backend=None,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_ignore_result=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_reject_on_worker_lost=True,
        broker_connection_retry_on_startup=True,
        worker_hijack_root_logger=False,
        timezone="UTC",
        enable_utc=True,
        beat_schedule=BEAT_SCHEDULE,
        # Spawned pool children rebuild the app from its config: this import brings them
        # the logging receiver below and the tasks.
        imports=[__name__],
    )
    return app


def hide_task_data(record: logging.LogRecord) -> bool:
    if not record.name.startswith("celery") or not isinstance(record.msg, str):
        return True
    if isinstance(record.args, Mapping):
        record.args = {
            key: "[hidden]" if key in _TASK_DATA else value for key, value in record.args.items()
        }
    elif isinstance(record.args, tuple) and record.msg in _REJECTED_KEPT:
        kept = _REJECTED_KEPT[record.msg]
        record.args = record.args[:kept] + ("[hidden]",) * (len(record.args) - kept)
    # The pool's debug line prints the whole task message, headers and body included.
    return not (record.name == "celery.concurrency.base" and record.msg.startswith("TaskPool"))


def configure_worker_logging(level: str, stream: IO[str] | None = None) -> None:
    # Kept out of core logging so the API process never imports Celery.
    configure_logging(level, stream)
    logging.getLogger().handlers[0].addFilter(hide_task_data)


def _setup_logging(**_: Any) -> None:
    configure_worker_logging(get_settings().log_level)


# A receiver here stops Celery from configuring logging itself.
signals.setup_logging.connect(_setup_logging, weak=False)


@cache
def _default_app() -> Celery:
    return create_celery(get_settings())


def __getattr__(name: str) -> Any:
    # Built on first access, so importing this module needs no settings (tests, tooling).
    if name == "app":
        return _default_app()
    raise AttributeError(name)
