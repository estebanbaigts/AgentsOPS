"""The Celery app configuration, the beat schedule and what Celery may log."""

import io
import json
import logging

import pytest
from celery import signals
from celery.app import trace
from celery.worker.consumer import consumer
from kombu.exceptions import DecodeError
from pydantic import SecretStr, ValidationError

from agentops_server.core.logging import configure_logging
from agentops_server.modules.runtime.queue import RUN_WORKFLOW
from agentops_server.worker import app as worker_app
from agentops_server.worker.app import configure_worker_logging, create_celery
from agentops_server.worker.schedule import BEAT_SCHEDULE, REAP_INTERVAL_S
from agentops_server.worker.tasks import REAP_ABANDONED, REAP_RUNTIME
from tests.conftest import offline_settings

BROKER = "redis://:broker-password-value@127.0.0.1:1/15"


def test_config_values() -> None:
    conf = create_celery(offline_settings(celery_broker_url=SecretStr(BROKER))).conf
    assert conf.broker_url == BROKER
    assert conf.result_backend is None
    assert (conf.task_serializer, conf.result_serializer) == ("json", "json")
    assert list(conf.accept_content) == ["json"]
    assert conf.task_ignore_result is True
    assert conf.task_acks_late is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.task_reject_on_worker_lost is True
    assert conf.broker_connection_retry_on_startup is True
    assert conf.worker_hijack_root_logger is False
    assert (conf.timezone, conf.enable_utc) == ("UTC", True)


def test_task_is_registered() -> None:
    app = create_celery(offline_settings(celery_broker_url=SecretStr(BROKER)))
    assert {REAP_ABANDONED, REAP_RUNTIME, RUN_WORKFLOW} <= app.tasks.keys()
    assert RUN_WORKFLOW == "agentops.run_workflow"


def test_missing_broker_is_refused() -> None:
    with pytest.raises(RuntimeError, match="AGENTOPS_CELERY_BROKER_URL is not set"):
        create_celery(offline_settings())


def test_default_app_is_built_on_access(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = offline_settings(celery_broker_url=SecretStr(BROKER), log_level="WARNING")
    monkeypatch.setattr(worker_app, "get_settings", lambda: settings)
    worker_app._default_app.cache_clear()
    try:
        assert worker_app.app is worker_app.app
        assert worker_app.app.conf.broker_url == BROKER
    finally:
        worker_app._default_app.cache_clear()
    with pytest.raises(AttributeError):
        _ = worker_app.nothing_here


def test_celery_logging_goes_through_core_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = offline_settings(log_level="WARNING")
    monkeypatch.setattr(worker_app, "get_settings", lambda: settings)
    try:
        signals.setup_logging.send(sender=None)
        assert logging.getLogger().level == logging.WARNING
        assert worker_app.hide_task_data in logging.getLogger().handlers[0].filters
    finally:
        configure_logging("INFO")


@pytest.mark.parametrize("url", ["amqp://u:broker-password-value@h//", "broker-password-value"])
def test_invalid_broker_is_refused_without_echo(url: str) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(celery_broker_url=SecretStr(url))
    assert "broker-password-value" not in str(caught.value)


def test_stale_timeout_bounds() -> None:
    assert offline_settings().sdk_stale_timeout_min == 30
    for value in (0, 1441):
        with pytest.raises(ValidationError):
            offline_settings(sdk_stale_timeout_min=value)


def test_beat_schedule() -> None:
    entry = BEAT_SCHEDULE["reap-abandoned-executions"]
    assert entry["task"] == REAP_ABANDONED == "agentops.reap_abandoned_executions"
    assert entry["schedule"] == REAP_INTERVAL_S == 60
    assert 0 < entry["options"]["expires"] < REAP_INTERVAL_S
    runtime = BEAT_SCHEDULE["reap-runtime-executions"]
    assert runtime["task"] == REAP_RUNTIME == "agentops.reap_runtime"
    assert (runtime["schedule"], runtime["options"]) == (REAP_INTERVAL_S, entry["options"])
    app = create_celery(offline_settings(celery_broker_url=SecretStr(BROKER)))
    assert app.conf.beat_schedule == BEAT_SCHEDULE


def test_task_args_and_results_are_not_logged() -> None:
    stream = io.StringIO()
    configure_worker_logging("INFO", stream=stream)
    try:
        context = {"id": "t1", "name": REAP_ABANDONED, "eta": None}
        received = {**context, "args": "('arg-value',)", "kwargs": "{'k': 'kwarg-value'}"}
        logging.getLogger("celery.worker.strategy").info(trace.LOG_RECEIVED, received)
        logging.getLogger("agentops").info("unrelated line")
        trace.info(trace.LOG_SUCCESS, {**context, "runtime": 0.1, "return_value": "result-value"})
        logging.getLogger("celery.app.trace").error(
            trace.LOG_FAILURE,
            {**received, "description": "raised unexpected", "exc": "ValueError()"},
        )
    finally:
        configure_logging("INFO")
    output = stream.getvalue()
    lines = [json.loads(line)["event"] for line in output.splitlines()]
    assert len(lines) == 4
    assert lines[1] == "unrelated line"
    assert lines[0] == f"Task {REAP_ABANDONED}[t1] received"
    assert lines[2] == f"Task {REAP_ABANDONED}[t1] succeeded in 0.1s: [hidden]"
    for value in ("arg-value", "kwarg-value", "result-value"):
        assert value not in output


@pytest.mark.parametrize(
    ("message", "args"),
    [
        (consumer.UNKNOWN_TASK_ERROR, ("KeyError('x')", "body-secret", "header-secret", {})),
        (consumer.INVALID_TASK_ERROR, ("ContentDisallowed()", "body-secret")),
        (
            consumer.MESSAGE_DECODE_ERROR,
            ("ValueError()", "json", "utf-8", "header-secret", "body-secret"),
        ),
        (
            consumer.MESSAGE_DECODE_ERROR,
            (
                DecodeError(UnicodeDecodeError("utf-8", b"\xffbody-secret", 0, 1, "invalid")),
                "json",
                "utf-8",
                "header-secret",
                "body-secret",
            ),
        ),
        (consumer.UNKNOWN_FORMAT, ("body-secret header-secret",)),
    ],
    ids=["unknown_task", "invalid_task", "decode_error", "decode_error_utf8", "unknown_format"],
)
def test_rejected_message_contents_are_not_logged(message: str, args: tuple[object, ...]) -> None:
    stream = io.StringIO()
    configure_worker_logging("INFO", stream=stream)
    try:
        logging.getLogger("celery.worker.consumer.consumer").error(message, *args)
    finally:
        configure_logging("INFO")
    output = stream.getvalue()
    assert len(output.splitlines()) == 1
    assert "body-secret" not in output
    assert "header-secret" not in output


def test_pool_apply_debug_line_is_dropped() -> None:
    stream = io.StringIO()
    configure_worker_logging("DEBUG", stream=stream)
    try:
        logging.getLogger("celery.concurrency.base").debug(
            "TaskPool: Apply %s (args:%s kwargs:%s)", "trace", "('arg-secret',)", "{}"
        )
    finally:
        configure_logging("INFO")
    assert "arg-secret" not in stream.getvalue()
