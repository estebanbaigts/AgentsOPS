"""Construction, validation, the insecure endpoint guard, no-op mode and the sink."""

import logging
import threading
from typing import Any

import httpx
import pytest

import agentops
from agentops import AgentOps, Span, Trace
from tests.conftest import KEY, drain, make, senders


def test_public_exports() -> None:
    assert agentops.__version__ == "0.1.0"
    assert {"AgentOps", "Trace", "Span", "__version__"} <= set(agentops.__all__)


def test_defaults_match_the_design(client: AgentOps) -> None:
    assert client.enabled
    assert client.endpoint == "http://localhost:8000"
    assert client.max_queue_size == 10_000
    assert (client.flush_interval, client.request_timeout, client.max_retries) == (2.0, 5.0, 5)
    assert client.verify is True
    assert client.redact is True


def test_key_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOPS_API_KEY", KEY)
    assert AgentOps().enabled


@pytest.mark.parametrize(
    "key", [None, "", "aok_short", "aok_ABCD1234_" + "0" * 64, "x" + KEY, KEY + "0"]
)
def test_missing_or_malformed_key_disables_with_one_warning(
    key: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    client = AgentOps(api_key=key)
    assert not client.enabled
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    with client.trace(agent_name="a") as trace, trace.span("s"):
        trace.llm_call("l", "openai", "gpt")
    assert drain(client) == []


def test_key_never_appears_in_repr_str_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="agentops")
    client = AgentOps(api_key=KEY)
    assert client.enabled
    assert KEY not in repr(client)
    assert KEY not in str(client)
    bad = AgentOps(api_key=KEY[:-1])
    assert KEY[:-1] not in repr(bad)
    assert all(KEY[:20] not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:8000",
        "http://127.0.0.1",
        "http://[::1]:8000",
        "HTTP://LOCALHOST:8000",
        "https://agentops.example.com",
        "https://agentops.example.com/prefix/",
    ],
)
def test_accepted_endpoints(endpoint: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    assert AgentOps(api_key=KEY, endpoint=endpoint).enabled
    assert caplog.records == []


def test_endpoint_trailing_slash_is_removed() -> None:
    client = AgentOps(api_key=KEY, endpoint="https://agentops.example.com/prefix/")
    assert client.endpoint == "https://agentops.example.com/prefix"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost.evil.com",
        "http://127.0.0.2",
        "http://example.com",
        "HTTP://EXAMPLE.COM",
        "http://localhost@evil.com",
        "https://user:pass@agentops.example.com",
        "http://evil.com\\@localhost",
        "ftp://localhost",
        "localhost:8000",
        "https://",
        "http://localhost:99999",
        "https://agentops.example.com/?x=1",
        "https://agentops.example.com/#frag",
        "https://agentops.example.com#",
        "https://agentops.example.com?",
        42,
    ],
)
def test_refused_endpoints_disable_with_one_error(
    endpoint: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    client = AgentOps(api_key=KEY, endpoint=endpoint)
    assert not client.enabled
    assert [r.levelno for r in caplog.records] == [logging.ERROR]


def test_allow_insecure_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    client = AgentOps(api_key=KEY, endpoint="http://agentops.internal", allow_insecure=True)
    assert client.enabled
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_allow_insecure_does_not_allow_userinfo() -> None:
    assert not AgentOps(api_key=KEY, endpoint="http://u@host", allow_insecure=True).enabled


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("flush_interval", 0),
        ("flush_interval", -1.0),
        ("flush_interval", float("inf")),
        ("flush_interval", float("nan")),
        ("flush_interval", "2"),
        ("max_queue_size", 0),
        ("max_queue_size", True),
        ("request_timeout", 0),
        ("request_timeout", False),
        ("max_retries", -1),
        ("max_retries", 11),
        ("verify", 1),
    ],
)
def test_invalid_numbers_raise_at_construction(option: str, value: Any) -> None:
    with pytest.raises(ValueError, match=option):
        AgentOps(api_key=KEY, **{option: value})


def test_bounds_are_inclusive() -> None:
    client = AgentOps(
        api_key=KEY,
        max_queue_size=1,
        max_retries=10,
        verify="/path/to/ca.pem",
    )
    assert client.enabled
    assert AgentOps(api_key=KEY, max_retries=0, flush_interval=0.01).enabled


@pytest.mark.parametrize("option", ["batch_size", "max_batch_bytes"])
def test_removed_batch_options_are_unknown_keywords(option: str) -> None:
    options: dict[str, Any] = {option: 100}
    with pytest.raises(TypeError, match=option):
        AgentOps(api_key=KEY, **options)


def test_disabled_client_is_a_working_no_op(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    client = AgentOps(enabled=False)
    trace = client.trace(agent_name="a", input={"q": 1})
    assert isinstance(trace, Trace)
    with trace as t:
        with t.span("s", kind="tool_call") as span:
            assert isinstance(span, Span)
            span.set_output(1)
            span.set_attribute("k", "v")
            span.set_attributes({"a": 1})
            span.set_usage(1, 2, 0.1)
        t.llm_call("l", "openai", "gpt", input_tokens=1)
        t.log_event("tool_call", "x")
        t.set_output({"a": 1})
        t.cancel()
    assert drain(client) == []
    assert caplog.records == []
    assert client.flush(timeout=1)
    client.shutdown()
    assert senders() == 0
    assert client.stats() == {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}


def test_disabled_client_still_validates_numbers() -> None:
    with pytest.raises(ValueError, match="max_retries"):
        AgentOps(enabled=False, max_retries=-1)


def test_queue_overflow_drops_new_items_and_counts(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    entered, release = threading.Event(), threading.Event()

    def stalled(request: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(10)
        return httpx.Response(200, json={"accepted": 1, "rejected": []})

    client = AgentOps(api_key=KEY, max_queue_size=3, _transport=httpx.MockTransport(stalled))
    with client.trace(agent_name="a") as trace:
        assert client.flush(timeout=0) is False
        assert entered.wait(10)
        for i in range(4):
            trace.log_event("custom", f"e{i}")
    assert client.stats()["dropped"] == 2
    release.set()
    assert client.flush(timeout=10)
    assert client.stats() == {"sent": 4, "dropped": 2, "rejected": 0, "retried": 0}
    assert [r.getMessage() for r in caplog.records] == [
        "agentops: the queue is full; new items are dropped"
    ]


def test_flush_and_shutdown_without_items_start_no_thread() -> None:
    client = make()
    assert client.flush()
    client.shutdown()
    client.shutdown()
    assert senders() == 0
    with client.trace(agent_name="a"):
        pass
    assert client.stats()["dropped"] == 2


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://user:s3cretpw@agentops.example.com",
        "https://agentops.example.com/?token=s3cretpw",
    ],
)
def test_refused_endpoint_never_shows_in_repr(endpoint: str) -> None:
    client = AgentOps(api_key=KEY, endpoint=endpoint)
    assert not client.enabled
    assert "s3cretpw" not in repr(client) + str(client) + client.endpoint


@pytest.mark.parametrize(
    "endpoint", ["http://local\thost", "http://localhost/\n@evil.com", "http://local\nhost/x"]
)
def test_endpoint_with_control_characters_is_refused(
    endpoint: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    assert not AgentOps(api_key=KEY, endpoint=endpoint).enabled
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
