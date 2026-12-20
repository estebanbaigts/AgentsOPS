"""Items the SDK builds validate against the ingest models and a real /ingest accepts them all."""

import math
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient

from agentops_server.modules.executions.schemas import IngestItem
from tests.executions.conftest import EXECUTIONS, get, ingest, spans_by_id
from tests.sdk_contract.conftest import load_sdk
from tests.tenants.conftest import Member

SECRET = "sk-" + "ant-api03-FAKEfakeFAKEfake0123456789"


class Doc:
    def __repr__(self) -> str:
        return "Doc(42)"


def _record(sdk_client: Any) -> list[str]:
    """A realistic agent run: three traces covering every item shape the SDK emits."""
    with sdk_client.trace(
        agent_name="research-agent",
        name="nightly",
        input={"q": "agents", "api_key": SECRET, "when": datetime.now(UTC), "raw": b"x"},
        metadata={"environment": "test", "score": math.nan},
    ) as ok:
        with ok.span("plan", kind="agent_decision") as plan:
            plan.set_output({"next": "search"})
        with ok.span("web_search", kind="tool_call", input={"query": "x"}) as search:
            search.set_attribute("http.status", 200)
            ok.llm_call(
                "rerank",
                "anthropic",
                "claude-sonnet-4",
                input=[{"role": "user", "content": "rank"}],
                output="done",
                input_tokens=812,
                output_tokens=240,
                latency_ms=1310,
                cost_usd=0.0123456789,
            )
            search.set_output({"results": [Doc()], "big": "z" * 300_000})
        ok.log_event("tool_call", "fetch", input={"url": "https://example.com"})
        ok.log_event("tool_result", "fetch", output={"status": 200})
        ok.log_event("llm_call", "dangling")
        ok.log_event("thought", "note", attributes={"k": 1})
        try:
            with ok.span("flaky", kind="retry", attempt=2):
                raise TimeoutError(f"upstream timed out, token {SECRET}")
        except TimeoutError:
            pass
        ok.set_output({"answer": 42})

    failed = sdk_client.trace(agent_name="other")

    def fail() -> None:
        with failed:
            failed.span("open").__enter__()
            raise ValueError("bad input")

    with pytest.raises(ValueError, match="bad"):
        fail()

    with sdk_client.trace(agent_name="research-agent") as cancelled:
        cancelled.cancel()
    return [ok.trace_id, failed.trace_id, cancelled.trace_id]


async def test_sdk_items_validate_and_are_accepted(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    sdk = load_sdk("agentops")
    key = ingest_key["Authorization"].removeprefix("Bearer ")
    sdk_client = sdk.AgentOps(api_key=key, endpoint="https://testserver")
    assert sdk_client.enabled
    traces = _record(sdk_client)
    items = sdk_client._drain()
    assert {i["type"] for i in items} == {"execution", "span", "completion"}
    assert {i["phase"] for i in items if i["type"] == "span"} == {
        "start",
        "end",
        "point",
        "complete",
    }
    for item in items:
        IngestItem.validate_python(item)
    assert SECRET not in repr(items)

    result = await ingest(client, ingest_key, items)
    assert result == {"accepted": len(items), "rejected": []}

    listed = await client.get(EXECUTIONS, headers=owner.headers)
    by_trace = {e["trace_id"]: e for e in listed.json()["data"]}
    ok, failed, cancelled = (by_trace[t] for t in traces)
    assert ok["status"] == "COMPLETED"
    assert ok["input_tokens"] == 812
    assert (failed["status"], failed["error_type"]) == ("FAILED", "ValueError")
    assert (cancelled["status"], cancelled["error_type"]) == ("FAILED", "Cancelled")

    tree = (await get(client, owner.headers, f"{ok['id']}/trace")).json()["data"]
    roots = {s["name"]: s for s in tree["spans"]}
    assert {"plan", "web_search", "fetch", "dangling", "note", "flaky"} <= set(roots)
    assert [c["name"] for c in roots["web_search"]["children"]] == ["rerank"]
    statuses = {s["name"]: s["status"] for s in tree["spans"]}
    assert (statuses["flaky"], statuses["dangling"], statuses["fetch"]) == ("error", "unset", "ok")


async def test_hostile_values_are_still_accepted(
    client: AsyncClient, owner: Member, ingest_key: dict[str, str]
) -> None:
    """Values the server refuses are cleaned by the SDK, so no item and no trace is lost."""
    sdk = load_sdk("agentops")
    key = ingest_key["Authorization"].removeprefix("Bearer ")
    sdk_client = sdk.AgentOps(api_key=key, endpoint="https://testserver")
    stripe = "sk_" + "live_FAKEfakeFAKEfake0123"
    with sdk_client.trace(
        agent_name="hostile",
        name="run\n2",
        input={"file": "caf\udce9"},
        metadata={"nul": "a\x00b", stripe: 1, "tiny": [1e-300] * 1000},
    ) as trace:
        for name in ["", "x" * 200, "line\nbreak", None, f"call {stripe}"]:
            with trace.span(name, attributes={"nul\x00": "\x00"}):
                pass
            trace.log_event("thought", name)
        with trace.span("state", attributes={"state": "pending"}) as span:
            span.set_attribute("state", "done")
    items = sdk_client._drain()
    for item in items:
        IngestItem.validate_python(item)
    assert await ingest(client, ingest_key, items) == {"accepted": len(items), "rejected": []}

    listed = await client.get(EXECUTIONS, headers=owner.headers)
    execution = next(e for e in listed.json()["data"] if e["trace_id"] == trace.trace_id)
    assert execution["status"] == "COMPLETED"
    stored = await spans_by_id(client, owner.headers, execution["id"])
    state = next(s for s in stored.values() if s["name"] == "state")
    assert state["attributes"] == {"state": "done"}
