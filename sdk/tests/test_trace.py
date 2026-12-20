"""Traces, spans, llm_call, nesting across threads and tasks, and exception handling."""

import asyncio
import contextvars
import json
import logging
import re
import threading
import traceback
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from agentops import AgentOps, Span, Trace
from agentops.context import current_span
from tests.conftest import KEY, by_name, drain, spans

ISO_MS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def test_trace_items_have_the_ingest_shape(client: AgentOps) -> None:
    with client.trace(
        agent_name="research-agent", name="nightly", input={"q": "x"}, metadata={"env": "dev"}
    ) as trace:
        trace.set_output({"answer": 42})
    execution, completion = drain(client)
    assert re.fullmatch(r"[0-9a-f]{32}", trace.trace_id)
    assert execution == {
        "type": "execution",
        "trace_id": trace.trace_id,
        "agent_name": "research-agent",
        "name": "nightly",
        "started_at": execution["started_at"],
        "input": {"q": "x"},
        "metadata": {"env": "dev"},
    }
    assert ISO_MS.match(execution["started_at"])
    assert completion == {
        "type": "completion",
        "trace_id": trace.trace_id,
        "status": "COMPLETED",
        "ended_at": completion["ended_at"],
        "output": {"answer": 42},
    }
    assert ISO_MS.match(completion["ended_at"])


def test_minimal_trace_omits_empty_fields(client: AgentOps) -> None:
    with client.trace(agent_name="a"):
        pass
    execution, completion = drain(client)
    assert set(execution) == {"type", "trace_id", "agent_name", "started_at"}
    assert set(completion) == {"type", "trace_id", "status", "ended_at"}


def test_agent_id_is_sent_as_a_string(client: AgentOps) -> None:
    agent = UUID("01936f3e-0000-7000-8000-000000000000")
    with client.trace(agent_id=agent):
        pass
    execution = drain(client)[0]
    assert execution["agent_id"] == str(agent)
    assert "agent_name" not in execution


@pytest.mark.parametrize("agent_id", ["not-a-uuid", "", 42])
def test_invalid_agent_id_gives_a_dummy_trace(
    client: AgentOps, agent_id: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_id=agent_id) as trace, trace.span("s"):
        pass
    assert drain(client) == []
    assert len(caplog.records) == 1


@pytest.mark.parametrize("agents", [{}, {"agent_name": "a", "agent_id": "b"}])
def test_exactly_one_agent_or_a_no_op(
    client: AgentOps, agents: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(**agents) as trace:
        trace.span("s").__enter__()
    assert drain(client) == []
    assert len(caplog.records) == 1


def test_non_dict_metadata_is_dropped_with_a_warning(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name="a", metadata=[1, 2]):  # type: ignore[arg-type]
        pass
    assert "metadata" not in drain(client)[0]
    assert len(caplog.records) == 1


def _fail() -> None:
    raise KeyError("missing")


def test_exception_fails_the_trace_and_is_reraised_with_its_traceback(client: AgentOps) -> None:
    def run() -> None:
        with client.trace(agent_name="a") as trace:
            trace.set_output("partial")
            _fail()

    with pytest.raises(KeyError) as info:
        run()
    assert info.value.args == ("missing",)
    frames = [f.name for f in traceback.extract_tb(info.value.__traceback__)]
    assert frames[-1] == "_fail"
    items = drain(client)
    error_span, completion = items[1], items[2]
    assert completion["status"] == "FAILED"
    assert completion["error"] == {"type": "KeyError", "message": "'missing'"}
    assert completion["output"] == "partial"
    assert error_span["kind"] == "error"
    assert error_span["phase"] == "point"
    assert error_span["status"] == "error"
    assert error_span["error"]["type"] == "KeyError"
    assert "_fail" in error_span["error"]["stack"]
    assert error_span["start_time"]


def test_exception_already_recorded_by_a_span_gets_no_extra_error_span(client: AgentOps) -> None:
    def run() -> None:
        with client.trace(agent_name="a") as trace, trace.span("work"):
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        run()
    items = drain(client)
    assert [(i["type"], i.get("phase")) for i in items] == [
        ("execution", None),
        ("span", "start"),
        ("span", "end"),
        ("completion", None),
    ]
    end = items[2]
    assert end["status"] == "error"
    assert end["error"]["type"] == "ValueError"
    assert end["error"]["message"] == "boom"
    assert "raise ValueError" in end["error"]["stack"]
    assert items[3]["status"] == "FAILED"


def test_base_exceptions_also_fail_the_trace(client: AgentOps) -> None:
    async def run() -> None:
        async with client.trace(agent_name="a"):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert drain(client)[-1]["error"]["type"] == "CancelledError"


def test_cancel_is_recorded_as_failed_cancelled(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.cancel()
    completion = drain(client)[-1]
    assert completion["status"] == "FAILED"
    assert completion["error"] == {"type": "Cancelled", "message": "trace.cancel() was called"}


def test_span_items(client: AgentOps) -> None:
    with (
        client.trace(agent_name="a") as trace,
        trace.span(
            "search", kind="tool_call", input={"q": "x"}, attributes={"k": 1}, attempt=2
        ) as span,
    ):
        span.set_output({"results": []})
        span.set_attribute("late", True)
        span.set_usage(10, 20, cost_usd=0.1234567)
    start, end = spans(drain(client))
    assert start == {
        "type": "span",
        "trace_id": trace.trace_id,
        "span_id": span.span_id,
        "kind": "tool_call",
        "name": "search",
        "phase": "start",
        "attempt": 2,
        "input": {"q": "x"},
        "start_time": start["start_time"],
    }
    assert end == {
        "type": "span",
        "trace_id": trace.trace_id,
        "span_id": span.span_id,
        "kind": "tool_call",
        "name": "search",
        "phase": "end",
        "attempt": 2,
        "attributes": {"k": 1, "late": True},
        "output": {"results": []},
        "usage": {"input_tokens": 10, "output_tokens": 20, "cost_usd": 0.123457},
        "end_time": end["end_time"],
        "status": "ok",
    }
    assert re.fullmatch(r"[0-9a-f]{16}", span.span_id)
    assert ISO_MS.match(start["start_time"])
    assert ISO_MS.match(end["end_time"])


def test_invalid_kind_and_attempt_fall_back_with_one_warning(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name="a") as trace:
        for _ in range(2):
            with trace.span("s", kind="execution", attempt=0):
                pass
        with trace.span("t", attempt=True):
            pass
    starts = [i for i in spans(drain(client)) if i["phase"] == "start"]
    assert [(i["kind"], i["attempt"]) for i in starts] == [("custom", 1)] * 3
    assert len(caplog.records) == 2


def test_invalid_usage_values_are_dropped(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name="a") as trace, trace.span("s") as span:
        span.set_usage(-1, True, cost_usd=2_000_000)
    end = spans(drain(client))[1]
    assert "usage" not in end
    assert len(caplog.records) == 1


def test_nesting_sets_parent_span_id(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace, trace.span("outer") as outer:
        with trace.span("inner") as inner:
            trace.llm_call("call", "openai", "gpt")
            trace.log_event("decision", "d")
        with trace.span("sibling"):
            pass
    items = drain(client)
    assert "parent_span_id" not in by_name(items, "outer")[0]
    assert by_name(items, "inner")[0]["parent_span_id"] == outer.span_id
    assert by_name(items, "call")[0]["parent_span_id"] == inner.span_id
    assert by_name(items, "d")[0]["parent_span_id"] == inner.span_id
    assert by_name(items, "sibling")[0]["parent_span_id"] == outer.span_id


def test_a_span_of_another_trace_is_not_a_parent(client: AgentOps) -> None:
    with (
        client.trace(agent_name="a") as first,
        first.span("outer"),
        client.trace(agent_name="b") as second,
        second.span("child"),
    ):
        pass
    assert "parent_span_id" not in by_name(drain(client), "child")[0]


def test_nesting_across_threads_with_copied_context(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace, trace.span("outer") as outer:

        def work(name: str) -> None:
            with trace.span(name):
                pass

        threads = [
            threading.Thread(target=contextvars.copy_context().run, args=(work, f"t{i}"))
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    items = drain(client)
    for i in range(4):
        assert by_name(items, f"t{i}")[0]["parent_span_id"] == outer.span_id


def test_nesting_across_asyncio_gather(client: AgentOps) -> None:
    async def child(trace: Trace, name: str) -> str:
        async with trace.span(name) as span:
            await asyncio.sleep(0)
            async with trace.span(name + ".leaf"):
                await asyncio.sleep(0)
            return span.span_id

    async def run() -> tuple[str, list[str]]:
        async with client.trace(agent_name="a") as trace, trace.span("root") as root:
            ids = await asyncio.gather(*(child(trace, f"c{i}") for i in range(3)))
        return root.span_id, list(ids)

    root_id, child_ids = asyncio.run(run())
    items = drain(client)
    for i, cid in enumerate(child_ids):
        assert by_name(items, f"c{i}")[0]["parent_span_id"] == root_id
        assert by_name(items, f"c{i}.leaf")[0]["parent_span_id"] == cid


def test_span_exited_in_another_context_does_not_crash(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        span = trace.span("s")
        contextvars.copy_context().run(span.__enter__)
        span.__exit__(None, None, None)
    assert [i["phase"] for i in spans(drain(client))] == ["start", "end"]


def test_span_outside_a_trace_is_a_no_op_with_one_warning(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    trace = client.trace(agent_name="a")
    with trace.span("before") as span:
        span.set_output(1)
    with trace:
        pass
    drain(client)
    with trace.span("after"), trace.span("again"):
        pass
    trace.llm_call("l", "openai", "gpt")
    trace.log_event("custom", "e")
    assert drain(client) == []
    messages = [r.getMessage() for r in caplog.records]
    assert messages == [
        "agentops: span outside an open trace is ignored",
        "agentops: llm_call outside an open trace is ignored",
        "agentops: log_event outside an open trace is ignored",
    ]


def test_span_created_open_but_entered_after_close(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        late = trace.span("late")
    drain(client)
    with late:
        pass
    assert drain(client) == []


def test_reentering_a_trace_does_nothing(client: AgentOps) -> None:
    trace = client.trace(agent_name="a")
    with trace, trace:
        pass
    with trace:
        pass
    assert [i["type"] for i in drain(client)] == ["execution", "completion"]


def test_spans_still_open_at_close_end_with_status_unset(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        dangling = trace.span("dangling").__enter__()
    items = drain(client)
    end = by_name(items, "dangling")[1]
    assert end["phase"] == "end"
    assert end["status"] == "unset"
    assert items[-1]["type"] == "completion"
    dangling.__exit__(None, None, None)
    assert drain(client) == []


def test_llm_call_is_one_complete_span(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.llm_call(
            "summarize",
            "anthropic",
            "claude-x",
            input=[{"role": "user", "content": "hi"}],
            output="hello",
            input_tokens=812,
            output_tokens=240,
            latency_ms=1310,
            cost_usd=0.01,
            attributes={"temperature": 0.2, "gen_ai.system": "ignored"},
        )
    (item,) = spans(drain(client))
    assert item["phase"] == "complete"
    assert item["kind"] == "llm_call"
    assert item["status"] == "ok"
    assert item["attributes"] == {
        "temperature": 0.2,
        "gen_ai.system": "anthropic",
        "gen_ai.request.model": "claude-x",
    }
    assert item["usage"] == {"input_tokens": 812, "output_tokens": 240, "cost_usd": 0.01}
    assert item["input"] == [{"role": "user", "content": "hi"}]
    assert item["output"] == "hello"
    start, end = (
        datetime.fromisoformat(item[k][:-1] + "+00:00") for k in ("start_time", "end_time")
    )
    assert abs((end - start).total_seconds() - 1.31) < 0.002


def test_llm_call_errors_and_statuses(client: AgentOps, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    try:
        raise TimeoutError("slow")
    except TimeoutError as exc:
        failure = exc
    with client.trace(agent_name="a") as trace:
        trace.llm_call("e1", "openai", "gpt", status="error", error=failure)
        trace.llm_call("e2", "openai", "gpt", status="error", error="rate limited")
        trace.llm_call("e3", "openai", "gpt", status="weird", latency_ms=float("nan"))
        trace.llm_call("e4", "openai", "gpt", latency_ms=-5)
    items = drain(client)
    e1, e2, e3, e4 = (by_name(items, n)[0] for n in ("e1", "e2", "e3", "e4"))
    assert e1["error"]["type"] == "TimeoutError"
    assert "raise TimeoutError" in e1["error"]["stack"]
    assert e2["error"] == {"type": "Error", "message": "rate limited"}
    assert e3["status"] == "unset"
    assert e3["start_time"] <= e3["end_time"]
    assert e4["start_time"] <= e4["end_time"]
    assert len(caplog.records) == 1


class Exploding:
    def __str__(self) -> str:
        raise RuntimeError("no str")

    def items(self) -> Any:
        raise RuntimeError("no items")


def test_sdk_failures_never_reach_user_code(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name="a") as trace:
        with trace.span("s", attributes=Exploding()) as span:  # type: ignore[arg-type]
            span.set_attribute(Exploding(), 1)  # type: ignore[arg-type]
            span.set_attributes(Exploding())  # type: ignore[arg-type]
        trace.llm_call("l", "p", "m", attributes=Exploding())  # type: ignore[arg-type]
        trace.llm_call("l", "p", "m", latency_ms="soon")  # type: ignore[arg-type]
        trace.log_event("tool_call", "t", attributes=Exploding())  # type: ignore[arg-type]
    items = drain(client)
    assert [i["type"] for i in items] == ["execution", "completion"]
    assert caplog.records
    assert all("Exploding" not in r.getMessage() for r in caplog.records)


def test_exception_with_failing_str_is_still_recorded(client: AgentOps) -> None:
    class WeirdError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no")

    def run() -> None:
        with client.trace(agent_name="a") as trace, trace.span("s"):
            raise WeirdError

    with pytest.raises(WeirdError):
        run()
    end = spans(drain(client))[1]
    assert end["error"]["type"] == "WeirdError"
    assert end["error"]["message"] == "[agentops:unrepresentable]"


def test_internal_failure_in_trace_creation_returns_a_dummy(
    client: AgentOps, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")

    def boom() -> str:
        raise OSError("no entropy")

    monkeypatch.setattr("agentops.trace.new_trace_id", boom)
    trace = client.trace(agent_name="a")
    assert isinstance(trace, Trace)
    with trace:
        pass
    assert drain(client) == []
    assert len(caplog.records) == 1


def test_internal_failure_in_span_creation_returns_a_dummy(
    client: AgentOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    with client.trace(agent_name="a") as trace:
        monkeypatch.setattr("agentops.trace.new_span_id", lambda: 1 / 0)
        span = trace.span("s")
        assert isinstance(span, Span)
        with span:
            pass
    assert [i["type"] for i in drain(client)] == ["execution", "completion"]


def test_redaction_can_be_turned_off() -> None:
    secret = "sk-" + "FAKEfakeFAKEfake0123456789"
    client = AgentOps(api_key=KEY, redact=False)
    with client.trace(agent_name="a", input={"password": "x", "v": secret}):
        pass
    assert drain(client)[0]["input"] == {"password": "x", "v": secret}


def test_redaction_covers_every_payload_field(client: AgentOps) -> None:
    secret = "sk-" + "FAKEfakeFAKEfake0123456789"

    def run() -> None:
        metadata = {"token": "t", "x": secret}
        with client.trace(agent_name="a", input=secret, metadata=metadata) as trace:
            trace.set_output(secret)
            with trace.span("s", input=secret, attributes={"k": secret}) as span:
                span.set_output(secret)
            raise RuntimeError(f"failed with {secret}")

    with pytest.raises(RuntimeError):
        run()
    items = drain(client)
    assert secret not in repr(items)
    assert items[0]["metadata"] == {"token": "[REDACTED:token]", "x": "[REDACTED:openai]"}
    assert items[-1]["error"]["message"] == "failed with [REDACTED:openai]"


SERVER_NAME = re.compile(r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]{1,100}$")


def test_names_always_fit_the_server_name_type(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    secret = "sk-" + "FAKEfakeFAKEfake0123456789"
    bad: list[Any] = ["", "   ", "line\nbreak", "x" * 200, None, 42, "\u202eevil", f"call {secret}"]
    with client.trace(agent_name="rev", name="run\n2") as trace:
        for name in bad:
            with trace.span(name):
                pass
            trace.log_event("thought", name)
            trace.llm_call(name, "openai", "gpt")
    items = drain(client)
    names = [i["name"] for i in items if "name" in i]
    assert len(spans(items)) == len(bad) * 4
    assert all(SERVER_NAME.fullmatch(n) and n == n.strip() for n in names), names
    assert secret not in repr(names)
    assert items[0]["name"] == "run2"
    assert len(caplog.records) == 1


@pytest.mark.parametrize("agent_name", ["", "  ", "a\nb", "x" * 101, 7])
def test_invalid_agent_name_gives_a_dummy_trace(
    client: AgentOps, agent_name: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name=agent_name) as trace, trace.span("s"):
        pass
    assert drain(client) == []
    assert len(caplog.records) == 1


def test_empty_trace_name_is_dropped(client: AgentOps) -> None:
    with client.trace(agent_name="a", name=" "):
        pass
    assert "name" not in drain(client)[0]


def test_attributes_are_sent_once_on_the_ending_event(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        with trace.span("s", attributes={"state": "pending"}) as span:
            span.set_attribute("state", "done")
        trace.log_event("tool_call", "t", attributes={"phase": "called"})
        trace.log_event("tool_result", "t", attributes={"phase": "returned"})
    start, end = by_name(items := drain(client), "s")
    assert "attributes" not in start
    assert end["attributes"] == {"state": "done"}
    opened, closed = by_name(items, "t")
    assert "attributes" not in opened
    assert closed["attributes"] == {"phase": "returned"}


def test_out_of_order_close_restores_the_nearest_open_span(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace, trace.span("root") as root:
        a, b = trace.span("A"), trace.span("B")
        a.__enter__()
        b.__enter__()
        a.__exit__(None, None, None)
        with trace.span("inner") as inner:
            pass
        b.__exit__(None, None, None)
        assert current_span.get() is root
        with trace.span("C") as c:
            pass
    assert inner.parent_span_id == b.span_id
    assert c.parent_span_id == root.span_id
    assert current_span.get() is None


def test_generator_closed_early_is_not_an_error(client: AgentOps) -> None:
    def stream(trace: Trace) -> Any:
        with trace.span("llm_stream", kind="llm_call"):
            yield from "abc"

    def run() -> Any:
        with client.trace(agent_name="a") as trace:
            yield from stream(trace)

    for _tok in stream(trace := client.trace(agent_name="b").__enter__()):
        break
    trace.__exit__(None, None, None)
    gen = run()
    next(gen)
    gen.close()
    items = drain(client)
    assert [s["status"] for s in spans(items) if s["phase"] == "end"] == ["ok", "ok"]
    assert [i["status"] for i in items if i["type"] == "completion"] == ["COMPLETED"] * 2
    assert not [s for s in spans(items) if s["kind"] == "error"]


def test_huge_latency_is_clamped_not_dropped(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.llm_call("x", "openai", "gpt-4o", latency_ms=1e18, input_tokens=1)
    (item,) = spans(drain(client))
    assert item["usage"] == {"input_tokens": 1}
    assert datetime.fromisoformat(item["start_time"][:-1]).year > 2000


def test_reusing_a_span_does_not_leak_the_context(
    client: AgentOps, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentops")
    with client.trace(agent_name="a") as trace:
        span = trace.span("outer")
        with span, span:
            pass
        with span:
            pass
        assert current_span.get() is None
        with trace.span("next") as after:
            pass
    assert after.parent_span_id is None
    assert [i["phase"] for i in by_name(drain(client), "outer")] == ["start", "end"]
    assert len(caplog.records) == 1


def test_metadata_and_attributes_lose_nul(client: AgentOps) -> None:
    with client.trace(agent_name="a", metadata={"m\x00": "x\x00y"}, input="in\x00") as trace:
        trace.log_event("thought", "t", attributes={"a": ["\x00"]})
    execution, point, _ = drain(client)
    assert "\\u0000" not in json.dumps([execution["metadata"], point["attributes"]])
    assert execution["input"] == "in\x00"


def test_attributes_are_measured_with_jsonb_spacing(client: AgentOps) -> None:
    numbers = list(range(10)) * 13000
    with client.trace(agent_name="a", metadata={"v": numbers}, input={"v": numbers}):
        pass
    execution = drain(client)[0]
    assert execution["metadata"]["agentops.truncated"] is True
    assert execution["input"] == {"v": numbers}


ERROR_TYPE = re.compile(r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]{1,128}$")


@pytest.mark.parametrize("cls_name", ["", "   ", "a\nb", "Bad\u202eErr", "E" * 200])
def test_odd_exception_class_names_give_a_server_error_type(
    client: AgentOps, cls_name: str
) -> None:
    odd = type(cls_name, (Exception,), {})
    with pytest.raises(odd), client.trace(agent_name="a") as trace, trace.span("s"):
        raise odd("boom")
    with client.trace(agent_name="b") as trace:
        trace.llm_call("l", "openai", "gpt", status="error", error=odd("x"))
    items = drain(client)
    types = [i["error"]["type"] for i in items if "error" in i]
    assert len(types) == 3
    assert all(ERROR_TYPE.fullmatch(t) and t == t.strip() for t in types), types


def test_surrogate_in_an_error_message_keeps_the_completion(client: AgentOps) -> None:
    with (
        pytest.raises(ValueError, match="caf"),
        client.trace(agent_name="a") as trace,
        trace.span("s"),
    ):
        raise ValueError("caf\udce9")
    with pytest.raises(ValueError, match="caf"), client.trace(agent_name="b"):
        raise ValueError("caf\udce9")
    items = drain(client)
    errors = [i["error"] for i in items if "error" in i]
    assert [i["status"] for i in items if i["type"] == "completion"] == ["FAILED", "FAILED"]
    assert all(e["message"] == "caf\ufffd" for e in errors)
    assert all("\ufffd" in e["stack"] for e in errors if "stack" in e)
    assert sum("stack" in e for e in errors) == 2
