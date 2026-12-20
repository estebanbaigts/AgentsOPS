"""Construction, validation, the insecure endpoint guard, no-op mode and the sink."""

import logging
from typing import Any

import pytest

import agentops
from agentops import AgentOps, Span, Trace
from tests.conftest import KEY, drain


def test_public_exports() -> None:
    assert agentops.__version__ == "0.1.0"
    assert {"AgentOps", "Trace", "Span", "__version__"} <= set(agentops.__all__)


def test_defaults_match_the_design(client: AgentOps) -> None:
    assert client.enabled
    assert client.endpoint == "http://localhost:8000"
    assert (client.batch_size, client.max_batch_bytes, client.max_queue_size) == (
        100,
        900_000,
        10_000,
    )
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
        ("batch_size", 0),
        ("batch_size", 501),
        ("batch_size", True),
        ("batch_size", 1.5),
        ("max_batch_bytes", 1_000_001),
        ("max_batch_bytes", 10),
        ("flush_interval", 0),
        ("flush_interval", -1.0),
        ("flush_interval", float("inf")),
        ("flush_interval", float("nan")),
        ("flush_interval", "2"),
        ("max_queue_size", 0),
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
        batch_size=500,
        max_batch_bytes=1_000_000,
        max_queue_size=1,
        max_retries=10,
        verify="/path/to/ca.pem",
    )
    assert client.enabled
    assert AgentOps(api_key=KEY, batch_size=1, max_retries=0, flush_interval=0.01).enabled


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
    client.flush(timeout=1)
    client.shutdown()
    assert client.stats() == {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}


def test_disabled_client_still_validates_numbers() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        AgentOps(enabled=False, batch_size=0)


def test_queue_overflow_drops_new_items_and_counts(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    client = AgentOps(api_key=KEY, max_queue_size=3)
    with client.trace(agent_name="a") as trace:
        for i in range(4):
            trace.log_event("custom", f"e{i}")
    assert client.stats() == {"sent": 0, "dropped": 3, "rejected": 0, "retried": 0}
    items = drain(client)
    assert [i["type"] for i in items] == ["execution", "span", "span"]
    assert [r.getMessage() for r in caplog.records] == [
        "agentops: the queue is full; new items are dropped"
    ]


def test_flush_and_shutdown_are_safe_no_ops(client: AgentOps) -> None:
    with client.trace(agent_name="a"):
        pass
    client.flush()
    client.flush(timeout=0.1)
    client.shutdown()
    client.shutdown()
    assert len(drain(client)) == 2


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
