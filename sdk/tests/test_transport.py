"""The sending thread: batching, the response table, flush, shutdown, fork and key hygiene."""

import gc
import gzip
import json
import logging
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import weakref
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import certifi
import httpx
import pytest

from agentops import AgentOps, __version__, transport
from agentops import client as client_module
from tests.conftest import KEY, senders

Reply = httpx.Response | Exception | Callable[[list[dict[str, Any]]], httpx.Response]
SECRET = "sk_" + "live_FAKEfakeFAKEfake0123"


def ok(items: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(200, json={"accepted": len(items), "rejected": []})


class Mock:
    """Scripted replies in order, then 200 for everything; keeps every request."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []
        self.batches: list[list[dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        items = json.loads(request.content)["items"]
        self.batches.append(items)
        reply = self.replies.pop(0) if self.replies else ok
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):  # a copy, since a response is read once
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)
        return reply(items)

    def sent(self) -> list[dict[str, Any]]:
        return [item for batch in self.batches for item in batch]


def new(mock: Mock, **options: Any) -> AgentOps:
    return AgentOps(api_key=KEY, _transport=httpx.MockTransport(mock), **options)


def execution(trace_id: str, **fields: Any) -> dict[str, Any]:
    return {"type": "execution", "trace_id": trace_id, "agent_name": "a", **fields}


def span(trace_id: str, name: str) -> dict[str, Any]:
    return {"type": "span", "trace_id": trace_id, "span_id": name, "name": name}


def completion(trace_id: str) -> dict[str, Any]:
    return {"type": "completion", "trace_id": trace_id, "status": "COMPLETED"}


def names(batch: list[dict[str, Any]]) -> list[str]:
    return [i.get("name", i["type"]) for i in batch]


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "BACKOFF_BASE", 0.0)


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    caplog.set_level(logging.DEBUG, logger="agentops")
    yield caplog
    text = "\n".join(r.getMessage() + str(r.exc_text) for r in caplog.records)
    assert KEY not in text
    assert KEY[4:12] not in text


def test_sends_one_compact_request_with_the_contract_headers(logs: Any) -> None:
    mock = Mock()
    client = new(mock, endpoint="https://agentops.example.com/prefix/")
    with client.trace(agent_name="a", input={"q": "café"}) as trace, trace.span("s"):
        pass
    assert client.flush(timeout=10)
    (request,) = mock.requests
    assert request.method == "POST"
    assert str(request.url) == "https://agentops.example.com/prefix/api/v1/ingest"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"] == f"agentops-python/{__version__}"
    assert request.headers["accept-encoding"] == "identity"
    assert "café".encode() in request.content
    assert b": " not in request.content
    assert request.content.startswith(b'{"items":[{"type":"execution"')
    assert names(mock.batches[0]) == ["execution", "s", "s", "completion"]
    assert client.stats() == {"sent": 4, "dropped": 0, "rejected": 0, "retried": 0}
    assert logs.records == []


def test_rejected_items_are_counted_and_logged_once_per_code(logs: Any) -> None:
    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        rejected = [
            {"index": 0, "code": "agent_inactive", "detail": "Agent is inactive"},
            {"index": 2, "code": "validation", "detail": "body.name: string_too_long"},
            {"index": 3, "code": "validation", "detail": "body.kind: enum"},
        ]
        return httpx.Response(200, json={"accepted": 1, "rejected": rejected})

    mock = Mock(ok, reply)
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    for name in ["a", "b", "c"]:
        client.enqueue(span("t1", name) | {"input": SECRET})
    assert client.flush(timeout=10)
    assert names(mock.batches[1]) == ["execution", "a", "b", "c"]
    # The repeated execution item is not a user item, so its rejection is not counted.
    assert client.stats() == {"sent": 2, "dropped": 0, "rejected": 2, "retried": 0}
    messages = [r.getMessage() for r in logs.records]
    assert len(messages) == 2
    assert "'agent_inactive'" in messages[0]
    assert "'validation'" in messages[1]
    assert "string_too_long" in messages[1]
    assert all(SECRET not in m for m in messages)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(503, headers={"Retry-After": "0"}),
        httpx.Response(500),
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_retryable_failures_are_retried(failure: Reply, no_backoff: None, logs: Any) -> None:
    mock = Mock(failure, failure)
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert len(mock.batches) == 3
    assert client.stats() == {"sent": 1, "dropped": 0, "rejected": 0, "retried": 2}
    assert logs.records == []


def test_retries_run_out_then_the_batch_is_dropped(no_backoff: None, logs: Any) -> None:
    mock = Mock(*[httpx.Response(503)] * 3)
    client = new(mock, max_retries=2)
    client.enqueue(execution("t1"))
    client.enqueue(span("t1", "s"))
    assert client.flush(timeout=10)
    assert len(mock.batches) == 3
    assert client.stats() == {"sent": 0, "dropped": 2, "rejected": 0, "retried": 2}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 2 item(s): status 503 after 2 retries"
    ]
    client.enqueue(span("t1", "next"))
    assert client.flush(timeout=10)
    assert client.stats()["sent"] == 1


def test_network_error_log_names_the_type_only(no_backoff: None, logs: Any) -> None:
    client = new(Mock(httpx.ConnectError(f"failed for {KEY}")), max_retries=0)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): ConnectError after 0 retries"
    ]


@pytest.mark.parametrize(
    ("retry_after", "retry", "expected"),
    [
        ("5", 0, 5.0),
        (" 7 ", 0, 7.0),
        ("0", 4, 0.0),
        ("120", 0, 60.0),
        ("999999", 0, 60.0),
        (None, 0, 0.5),
        (None, 3, 4.0),
        (None, 10, 30.0),
        ("-1", 1, 1.0),
        ("1.5", 0, 0.5),
        ("1" * 40, 0, 0.5),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 2, 2.0),
        ("", 0, 0.5),
    ],
)
def test_retry_delay(
    retry_after: str | None, retry: int, expected: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    assert transport.retry_delay(retry_after, retry) == expected


def test_backoff_has_full_jitter() -> None:
    delays = {transport.retry_delay(None, 2) for _ in range(50)}
    assert all(0 <= d <= 2.0 for d in delays)
    assert len(delays) > 1


def test_retry_waits_the_retry_after_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str | None, int]] = []

    def delay(retry_after: str | None, retry: int) -> float:
        calls.append((retry_after, retry))
        return 0.0

    monkeypatch.setattr(transport, "retry_delay", delay)
    mock = Mock(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503))
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert calls == [("7", 0), (None, 1)]


def test_413_splits_recursively_and_keeps_execution_items(logs: Any) -> None:
    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        return httpx.Response(413) if len(items) > 3 else ok(items)

    mock = Mock(*[reply] * 20)
    client = new(mock)
    client.enqueue(execution("t1"))
    for i in range(7):
        client.enqueue(span("t1", f"s{i}"))
    assert client.flush(timeout=10)
    accepted = [b for b in mock.batches if len(b) <= 3]
    assert all(b[0]["type"] == "execution" for b in accepted)
    assert [n for b in accepted for n in names(b) if n != "execution"] == [
        f"s{i}" for i in range(7)
    ]
    assert client.stats() == {"sent": 8, "dropped": 0, "rejected": 0, "retried": 0}
    assert logs.records == []


def test_413_on_a_single_item_drops_only_that_item(logs: Any) -> None:
    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        return httpx.Response(413) if "big" in names(items) else ok(items)

    mock = Mock(*[reply] * 10)
    client = new(mock)
    client.enqueue(execution("t1"))
    for name in ["a", "big", "b", "c"]:
        client.enqueue(span("t1", name))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 4, "dropped": 1, "rejected": 0, "retried": 0}
    assert ["execution", "big"] in [names(b) for b in mock.batches]
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): an item still too large for the server (413)"
    ]


def test_422_drops_the_batch_and_logs_the_title_only(logs: Any) -> None:
    problem = {"title": "Validation failed", "status": 422, "detail": "the detail " + SECRET}
    mock = Mock(httpx.Response(422, json=problem))
    client = new(mock)
    client.enqueue(execution("t1"))
    client.enqueue(span("t1", "s"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 0, "dropped": 2, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 2 item(s): the server refused the batch (422 'Validation failed')"
    ]


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_disables_sending_for_good(status: int, logs: Any) -> None:
    entered, release = threading.Event(), threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        entered.set()
        release.wait(10)
        return httpx.Response(status, json={"title": "Unauthorized"})

    mock = Mock(reply)
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=0) is False
    assert entered.wait(10)
    client.enqueue(span("t1", "queued"))
    release.set()
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "later"))
    assert len(mock.requests) == 1
    assert client.stats() == {"sent": 0, "dropped": 3, "rejected": 0, "retried": 0}
    assert [(r.levelno, r.getMessage()) for r in logs.records] == [
        (
            logging.ERROR,
            f"agentops: the server refused the API key ({status}); sending is disabled for "
            "this client",
        )
    ]
    client._transport._thread.join(10)  # type: ignore[union-attr]
    assert senders() == 0


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(302, headers={"Location": "https://evil.example.com"}),
        httpx.Response(404),
        httpx.Response(422, content=b"<html>"),
        httpx.Response(400),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"accepted": 1}),
        httpx.Response(200, json={"accepted": 1, "rejected": [{"index": 9, "code": "x"}]}),
        httpx.Response(
            200, json={"accepted": 0, "rejected": [{"index": False, "code": "x", "detail": "d"}]}
        ),
        httpx.Response(200, content=b" " * (transport.MAX_RESPONSE_BYTES + 1)),
        RuntimeError("boom"),
    ],
)
def test_other_replies_drop_the_batch_with_one_warning(reply: Reply, logs: Any) -> None:
    mock = Mock(reply)
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 0}
    assert len(mock.requests) == 1
    assert [r.levelno for r in logs.records] == [logging.WARNING]
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    assert client.stats()["sent"] == 1


def test_thread_survives_an_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, logs: Any
) -> None:
    real = transport.assemble
    calls = iter([ValueError, None, ValueError, None])

    def flaky(*args: Any) -> Any:
        error = next(calls)
        if error:
            raise error("broken")
        return real(*args)

    monkeypatch.setattr(transport, "assemble", flaky)
    mock = Mock()
    client = new(mock)
    for i in range(4):
        client.enqueue(execution(f"t{i}"))
        assert client.flush(timeout=10)
    assert len(mock.batches) == 2
    assert client.stats() == {"sent": 2, "dropped": 2, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: the sender hit an unexpected ValueError; it continues"
    ]


def test_an_unexpected_exception_in_one_half_of_a_split_keeps_the_other(
    monkeypatch: pytest.MonkeyPatch, logs: Any
) -> None:
    real = transport.assemble

    def flaky(entries: Any, execs: Any) -> Any:
        if len(entries) == 1 and entries[0][0]["trace_id"] == "t0":
            raise ValueError("broken")
        return real(entries, execs)

    monkeypatch.setattr(transport, "assemble", flaky)
    mock = Mock(httpx.Response(413))
    client = new(mock)
    client.enqueue(execution("t0"))
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert [names(b) for b in mock.batches] == [["execution", "execution"], ["execution"]]
    assert client.stats() == {"sent": 1, "dropped": 1, "rejected": 0, "retried": 0}


def test_batches_keep_queue_order_and_repeat_the_execution_item() -> None:
    mock = Mock()
    client = new(mock)
    with client.trace(agent_name="a") as trace:
        for i in range(250):
            trace.log_event("custom", f"e{i}")
    assert client.flush(timeout=10)
    assert [len(b) for b in mock.batches] == [100, 100, 54]
    assert all(b[0]["type"] == "execution" for b in mock.batches)
    events = [i["name"] for b in mock.batches for i in b if i["type"] == "span"]
    assert events == [f"e{i}" for i in range(250)]
    assert mock.batches[-1][-1]["type"] == "completion"
    assert client.stats()["sent"] == 252


def test_execution_item_is_forgotten_once_the_completion_is_sent() -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1"))
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "a"))
    client.enqueue(completion("t1"))
    client.enqueue(span("t2", "b"))
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "late"))
    client.enqueue(span("t2", "c"))
    assert client.flush(timeout=10)
    assert [[(i["type"], i["trace_id"]) for i in b] for b in mock.batches[1:]] == [
        [
            ("execution", "t1"),
            ("span", "t1"),
            ("completion", "t1"),
            ("execution", "t2"),
            ("span", "t2"),
        ],
        [("span", "t1"), ("execution", "t2"), ("span", "t2")],
    ]


def test_execution_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "MAX_TRACES", 2)
    mock = Mock()
    client = new(mock)
    for trace_id in ["t1", "t2", "t3"]:
        client.enqueue(execution(trace_id))
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "a"))
    client.enqueue(span("t3", "b"))
    assert client.flush(timeout=10)
    assert [i["type"] for i in mock.batches[1]] == ["span", "execution", "span"]


def test_a_full_batch_of_100_items_leaves_without_flush() -> None:
    sent = threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        sent.set()
        return ok(items)

    mock = Mock(reply)
    client = new(mock, flush_interval=3600)
    for i in range(100):
        client.enqueue(execution(f"t{i}"))
    assert sent.wait(10)
    assert [len(b) for b in mock.batches] == [100]


def test_a_repeated_execution_item_never_makes_a_batch_of_101() -> None:
    mock = Mock()
    client = new(mock, flush_interval=3600)
    client.enqueue(execution("old"))
    assert client.flush(timeout=10)
    for i in range(99):
        client.enqueue(execution(f"t{i}"))
    client.enqueue(span("old", "late"))
    assert client.flush(timeout=10)
    assert [len(b) for b in mock.batches] == [1, 99, 2]
    assert names(mock.batches[2]) == ["execution", "late"]


def test_batches_are_cut_before_900_000_bytes() -> None:
    mock = Mock()
    client = new(mock)
    for i in range(3):
        client.enqueue(execution(f"t{i}", input="x" * 400_000))
    client.enqueue(execution("small"))
    assert client.flush(timeout=10)
    assert [len(b) for b in mock.batches] == [2, 2]
    assert all(len(r.content) <= transport.MAX_BATCH_BYTES for r in mock.requests)


def test_the_repeated_execution_item_counts_toward_the_cut() -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1", input="x" * 400_000))
    assert client.flush(timeout=10)
    client.enqueue(span("t2", "a") | {"input": "y" * 450_000})
    client.enqueue(span("t1", "b") | {"input": "y" * 100_000})
    assert client.flush(timeout=10)
    assert [names(b) for b in mock.batches[1:]] == [["a"], ["execution", "b"]]


def test_an_oversized_item_is_dropped_before_sending(logs: Any) -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1", input="x" * transport.MAX_BATCH_BYTES))
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    assert [names(b) for b in mock.batches] == [["execution"]]
    assert client.stats() == {"sent": 1, "dropped": 1, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: an item over 900000 bytes was dropped"
    ]


def test_an_item_that_cannot_be_encoded_is_dropped(logs: Any) -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1", input=float("nan")))
    client.enqueue(execution("t2", input=object()))
    client.enqueue(execution("t3"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 1, "dropped": 2, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: an item could not be encoded (ValueError)"
    ]


def test_flush_interval_sends_without_flush() -> None:
    sent = threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        sent.set()
        return ok(items)

    client = new(Mock(reply), flush_interval=0.01)
    client.enqueue(execution("t1"))
    assert sent.wait(10)


def test_flush_returns_false_on_timeout_then_true() -> None:
    release = threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        release.wait(10)
        return ok(items)

    client = new(Mock(reply))
    client.enqueue(execution("t1"))
    assert client.flush(timeout=0.01) is False
    release.set()
    assert client.flush() is True
    assert client.flush(timeout="soon") is False  # type: ignore[arg-type]


def test_flush_from_many_threads() -> None:
    mock = Mock()
    client = new(mock)
    results: list[bool] = []

    def work(n: int) -> None:
        with client.trace(agent_name="a") as trace:
            trace.log_event("custom", f"e{n}")
        results.append(client.flush(timeout=10))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [True] * 8
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 24, "dropped": 0, "rejected": 0, "retried": 0}


def test_shutdown_is_idempotent_and_later_items_are_dropped() -> None:
    mock = Mock()
    client = new(mock)
    with client.trace(agent_name="a"):
        pass
    client.shutdown()
    client.shutdown(timeout=None)
    assert senders() == 0
    assert client._transport._http.is_closed  # type: ignore[union-attr]
    with client.trace(agent_name="a"):
        pass
    assert client.flush(timeout=10)
    assert len(mock.requests) == 1
    assert client.stats() == {"sent": 2, "dropped": 2, "rejected": 0, "retried": 0}


def test_shutdown_timeout_drops_what_is_left(no_backoff: None) -> None:
    release = threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        release.wait(10)
        return httpx.Response(503)

    client = new(Mock(reply))
    client.enqueue(execution("t1"))
    client.enqueue(execution("t2"))
    start = time.monotonic()
    client.shutdown(timeout=0.01)
    assert time.monotonic() - start < 2
    release.set()
    client._transport._thread.join(10)  # type: ignore[union-attr]
    assert client.stats() == {"sent": 0, "dropped": 2, "rejected": 0, "retried": 0}


def test_disabled_client_starts_no_thread() -> None:
    client = AgentOps(enabled=False)
    with client.trace(agent_name="a") as trace, trace.span("s"):
        pass
    assert client.flush() is True
    assert senders() == 0


def test_bad_ca_bundle_disables_sending(logs: Any) -> None:
    client = AgentOps(api_key=KEY, verify="/nonexistent/ca.pem")
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats()["dropped"] == 1
    assert [r.getMessage() for r in logs.records] == [
        "agentops: the sender could not start (FileNotFoundError); sending is disabled"
    ]


def test_ca_bundle_path_builds_a_context() -> None:
    mock = Mock()
    client = AgentOps(api_key=KEY, verify=certifi.where(), _transport=httpx.MockTransport(mock))
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert len(mock.requests) == 1


def test_registry_does_not_keep_a_client_alive() -> None:
    client = AgentOps(api_key=KEY)
    assert client in client_module._clients
    ref = weakref.ref(client)
    del client
    gc.collect()
    assert ref() is None


def test_atexit_hook_shuts_live_clients_down() -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1"))
    client_module._shutdown_all()
    assert len(mock.requests) == 1
    client.enqueue(execution("t2"))
    assert client.stats() == {"sent": 1, "dropped": 1, "rejected": 0, "retried": 0}


def test_fork_hook_gives_each_client_a_fresh_transport() -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    parent = client._transport
    client_module._after_fork_in_child()
    parent.shutdown(10)  # type: ignore[union-attr]  # a real child has no parent thread
    assert client.stats() == {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    assert client.stats()["sent"] == 1


def test_pid_change_resets_the_transport_on_enqueue() -> None:
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    parent = client._transport
    client._pid = -1
    client.enqueue(execution("t2"))
    parent.shutdown(10)  # type: ignore[union-attr]
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 1, "dropped": 0, "rejected": 0, "retried": 0}


def test_repr_hides_the_key() -> None:
    client = new(Mock())
    assert KEY not in repr(client._transport)
    assert KEY not in repr(client)


class Loopback:
    """A real HTTP server on 127.0.0.1 that records requests and answers with self.reply."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], bytes]] = []
        self.tunnels: list[str] = []
        self.reply: Callable[[BaseHTTPRequestHandler], None] = self.accept
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append((self.path, dict(self.headers), body))
                outer.reply(self)

            def do_CONNECT(self) -> None:
                outer.tunnels.append(self.path)
                self.send_error(502)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @staticmethod
    def accept(handler: BaseHTTPRequestHandler) -> None:
        body = json.dumps({"accepted": 1, "rejected": []}).encode()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def items(self) -> list[dict[str, Any]]:
        return [i for _, _, body in self.requests for i in json.loads(body)["items"]]

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server() -> Iterator[Loopback]:
    loopback = Loopback()
    yield loopback
    loopback.close()


def test_real_sending_end_to_end(server: Loopback, logs: Any) -> None:
    client = AgentOps(api_key=KEY, endpoint=server.url)
    with client.trace(agent_name="a"):
        pass
    assert client.flush(timeout=10)
    ((path, headers, _),) = server.requests
    assert path == "/api/v1/ingest"
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert [i["type"] for i in server.items()] == ["execution", "completion"]
    assert client.stats()["sent"] == 2
    assert logs.records == []


def test_real_read_timeout(server: Loopback, logs: Any) -> None:
    def hang(handler: BaseHTTPRequestHandler) -> None:
        server.release.wait(10)

    server.reply = hang
    client = AgentOps(api_key=KEY, endpoint=server.url, request_timeout=0.1, max_retries=0)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats()["dropped"] == 1
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): ReadTimeout after 0 retries"
    ]


def test_real_connection_refused(no_backoff: None, logs: Any) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = AgentOps(api_key=KEY, endpoint=f"http://127.0.0.1:{port}", max_retries=1)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 1}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): ConnectError after 1 retries"
    ]


def test_real_redirect_is_not_followed(server: Loopback, logs: Any) -> None:
    def redirect(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(307)
        handler.send_header("Location", f"{server.url}/elsewhere")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    server.reply = redirect
    client = AgentOps(api_key=KEY, endpoint=server.url)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert [path for path, _, _ in server.requests] == ["/api/v1/ingest"]
    assert client.stats()["dropped"] == 1
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): unexpected status 307"
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_forked_child_sends_its_own_items(server: Loopback) -> None:
    entered, release = threading.Event(), threading.Event()

    def hold_parent_2(handler: BaseHTTPRequestHandler) -> None:
        if b"parent-2" in server.requests[-1][2]:
            entered.set()
            release.wait(10)
        Loopback.accept(handler)

    server.reply = hold_parent_2
    client = AgentOps(api_key=KEY, endpoint=server.url)
    client.enqueue(execution("parent-1"))
    assert client.flush(timeout=10)
    client.enqueue(execution("parent-2"))
    client.flush(timeout=0)
    assert entered.wait(10)  # the parent thread is inside a request
    client.enqueue(execution("parent-3"))  # queued in the parent at fork time

    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            fresh = client.stats() == {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}
            client.enqueue(execution("child-1"))
            if fresh and client.flush(timeout=10) and client.stats()["sent"] == 1:
                code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    release.set()
    assert client.flush(timeout=10)
    assert os.waitstatus_to_exitcode(status) == 0
    sent = sorted(i["trace_id"] for i in server.items())
    assert sent == ["child-1", "parent-1", "parent-2", "parent-3"]
    assert client.stats() == {"sent": 3, "dropped": 0, "rejected": 0, "retried": 0}


def test_a_big_item_leaves_without_its_repeat_when_both_do_not_fit(logs: Any) -> None:
    mock = Mock()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:  # the server's 1 MiB limit
        return httpx.Response(413) if len(mock.requests[-1].content) > 1_048_576 else ok(items)

    mock.replies = [reply] * 5
    client = new(mock)
    client.enqueue(execution("t1", input="x" * 520_000))
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "big") | {"input": "y" * 700_000})
    client.enqueue(span("t1", "small"))
    assert client.flush(timeout=10)
    assert [names(b) for b in mock.batches[1:]] == [["big", "small"]]
    assert all(len(r.content) <= transport.MAX_BATCH_BYTES for r in mock.requests)
    assert client.stats() == {"sent": 3, "dropped": 0, "rejected": 0, "retried": 0}


def test_the_sender_never_reads_system_proxies(
    server: Loopback, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = AgentOps(api_key=KEY, endpoint=server.url)

    def boom(*args: Any) -> Any:  # macOS system proxies crash a forked child
        raise RuntimeError("proxy lookup in the sender")

    for name in ["httpx._utils.getproxies", "urllib.request.getproxies"]:
        monkeypatch.setattr(name, boom)
    monkeypatch.setattr(urllib.request, "proxy_bypass", boom)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats()["sent"] == 1


def test_proxy_variables_never_see_a_plain_http_endpoint(
    server: Loopback, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = Loopback()
    try:
        for name in ["no_proxy", "NO_PROXY", "http_proxy", "all_proxy"]:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("ALL_PROXY", proxy.url)
        client = AgentOps(api_key=KEY, endpoint=server.url)
        client.enqueue(execution("t1"))
        assert client.flush(timeout=10)
        assert proxy.requests == []
        assert len(server.requests) == 1
    finally:
        proxy.close()


@pytest.mark.parametrize(
    ("endpoint", "env", "expected"),
    [
        ("https://a.example.com", {"HTTPS_PROXY": "http://p:1"}, "http://p:1"),
        ("https://a.example.com", {"ALL_PROXY": "p:2"}, "http://p:2"),
        ("https://a.example.com", {"HTTPS_PROXY": "http://p:1", "NO_PROXY": "example.com"}, None),
        ("https://a.example.com", {"HTTPS_PROXY": "http://p:1", "NO_PROXY": "*"}, None),
        ("http://localhost:8000", {"HTTP_PROXY": "http://p:1", "ALL_PROXY": "p:2"}, None),
    ],
)
def test_proxy_for(
    endpoint: str, env: dict[str, str], expected: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ["proxy", "PROXY"]:
        for scheme in ["http_", "https_", "all_", "no_"]:
            monkeypatch.delenv(scheme + name, raising=False)
            monkeypatch.delenv((scheme + name).upper(), raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert transport.proxy_for(endpoint) == expected


def test_an_https_endpoint_goes_through_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Loopback()
    try:
        for name in ["no_proxy", "NO_PROXY", "https_proxy"]:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        client = AgentOps(api_key=KEY, endpoint="https://agentops.example.com", max_retries=0)
        client.enqueue(execution("t1"))
        assert client.flush(timeout=10)
        assert proxy.tunnels == ["agentops.example.com:443"]
    finally:
        proxy.close()


def test_a_thread_that_cannot_start_drops_the_item_and_tries_again(
    monkeypatch: pytest.MonkeyPatch, logs: Any
) -> None:
    real = threading.Thread.start
    failed: list[bool] = []

    def start(self: threading.Thread) -> None:
        if self.name == "agentops-transport" and not failed:
            failed.append(True)
            raise RuntimeError("can't start new thread")
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    mock = Mock()
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=1)
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    client.shutdown()
    assert client.stats() == {"sent": 1, "dropped": 1, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in logs.records] == [
        "agentops: the sender thread could not start (RuntimeError); the item was dropped"
    ]


def test_a_client_dropped_without_shutdown_is_collected_and_its_thread_ends() -> None:
    mock = Mock()
    client = new(mock, flush_interval=3600)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    client.enqueue(execution("t2"))
    thread = client._transport._thread  # type: ignore[union-attr]
    ref = weakref.ref(client)
    del client
    gc.collect()
    assert ref() is None
    thread.join(10)  # type: ignore[union-attr]
    assert not thread.is_alive()  # type: ignore[union-attr]
    assert [i["trace_id"] for i in mock.sent()] == ["t1", "t2"]


def test_exit_flushes_every_client_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def hang(items: list[dict[str, Any]]) -> httpx.Response:
        release.wait(10)
        return ok(items)

    dead, good = new(Mock(hang)), new(Mock(), flush_interval=60)
    dead.enqueue(execution("d1"))
    good.enqueue(execution("g1"))
    monkeypatch.setattr(client_module, "_EXIT_TIMEOUT", 0.5)
    monkeypatch.setattr(client_module, "_clients", [dead, good])
    try:
        client_module._shutdown_all()
        assert good.stats()["sent"] == 1
    finally:
        release.set()


@pytest.mark.parametrize("status", [None, 401])
def test_a_stopped_client_stays_stopped_in_a_forked_child(status: int | None, logs: Any) -> None:
    mock = Mock(*([httpx.Response(status)] if status else []))
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    client.shutdown()
    client_module._after_fork_in_child()
    client.enqueue(execution("t2"))
    assert client.flush(timeout=10)
    assert len(mock.requests) == 1
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 0}
    assert senders() == 0


@pytest.mark.parametrize(
    "head",
    [b"HTTP/1.1 503 X\r\nX-Pad: ", b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"],
)
def test_a_dripping_server_cannot_hold_the_sender(head: bytes, no_backoff: None, logs: Any) -> None:
    stop = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65_536)
            conn.sendall(head)
            while not stop.wait(0.05):
                try:
                    conn.sendall(b"x")
                except OSError:
                    break
        conn, _ = listener.accept()  # the retry gets a normal answer
        with conn:
            conn.recv(65_536)
            body = b'{"accepted":1,"rejected":[]}'
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))

    threading.Thread(target=serve, daemon=True).start()
    port = listener.getsockname()[1]
    client = AgentOps(
        api_key=KEY, endpoint=f"http://127.0.0.1:{port}", request_timeout=0.2, max_retries=1
    )
    client.enqueue(execution("t1"))
    try:
        assert client.flush(timeout=5)
    finally:
        stop.set()
        listener.close()
    assert client.stats() == {"sent": 1, "dropped": 0, "rejected": 0, "retried": 1}
    assert logs.records == []


def test_shutdown_returns_once_the_thread_counted_its_batch() -> None:
    entered = threading.Event()

    def reply(items: list[dict[str, Any]]) -> httpx.Response:
        entered.set()
        return httpx.Response(503, headers={"Retry-After": "60"})

    client = new(Mock(reply))
    client.enqueue(execution("t1"))
    client.flush(timeout=0)
    assert entered.wait(10)
    client.shutdown(timeout=0)
    assert not client._transport._thread.is_alive()  # type: ignore[union-attr]
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 0}


def test_execution_cache_is_bounded_in_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "MAX_TRACE_BYTES", 2_500)
    mock = Mock()
    client = new(mock)
    for trace_id in ["t1", "t2", "t3"]:
        client.enqueue(execution(trace_id, input="x" * 1_000))
    assert client.flush(timeout=10)
    client.enqueue(span("t1", "a"))
    client.enqueue(span("t3", "b"))
    assert client.flush(timeout=10)
    assert [i["type"] for i in mock.batches[1]] == ["span", "execution", "span"]
    assert all(isinstance(v, bytes) for v in client._transport._execs.values())  # type: ignore[union-attr]


def test_a_reply_over_the_read_cap_is_not_read_past_it(logs: Any) -> None:
    body = b'{"accepted":1,"rejected":[]}' + b" " * (4 * transport.MAX_RESPONSE_BYTES)
    read = []

    def chunks() -> Iterator[bytes]:
        for start in range(0, len(body), 4096):
            read.append(start)
            yield body[start : start + 4096]

    mock = Mock(lambda items: httpx.Response(200, content=chunks()))
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 0}
    assert len(read) * 4096 <= 2 * transport.MAX_RESPONSE_BYTES
    assert [r.getMessage() for r in logs.records] == [
        "agentops: dropped 1 item(s): the response could not be read"
    ]


@pytest.mark.parametrize("status", [200, 422])
def test_a_compressed_reply_is_never_decoded(status: int, logs: Any) -> None:
    body = gzip.compress(b'{"accepted":1,"rejected":[],"title":"t"}')
    headers = {"Content-Encoding": "gzip"}
    mock = Mock(lambda items: httpx.Response(status, headers=headers, content=body))
    client = new(mock)
    client.enqueue(execution("t1"))
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 0, "dropped": 1, "rejected": 0, "retried": 0}
    assert len(logs.records) == 1
    assert "'t'" not in logs.records[0].getMessage()


def test_exit_sends_what_was_never_flushed(server: Loopback) -> None:
    script = (
        "import sys\n"
        "from agentops import AgentOps\n"
        "client = AgentOps(api_key=sys.argv[1], endpoint=sys.argv[2], flush_interval=3600)\n"
        "client.enqueue({'type': 'execution', 'trace_id': 'at-exit', 'agent_name': 'a'})\n"
    )
    subprocess.run([sys.executable, "-c", script, KEY, server.url], check=True, timeout=30)  # noqa: S603
    assert [i["trace_id"] for i in server.items()] == ["at-exit"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_forked_child_never_touches_the_parent_queue() -> None:
    client = new(Mock())
    held, release = threading.Event(), threading.Event()

    def hold() -> None:  # a user thread inside put_nowait at fork time
        with client._transport._queue.mutex:  # type: ignore[union-attr]
            held.set()
            release.wait(10)

    threading.Thread(target=hold, daemon=True).start()
    assert held.wait(10)
    pid = os.fork()
    if pid == 0:
        signal.alarm(5)  # a hang kills the child, so the parent sees a signal
        del client
        gc.collect()
        os._exit(0)
    release.set()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
