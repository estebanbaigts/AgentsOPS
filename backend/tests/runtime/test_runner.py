"""The runner against the database: steps, branches, references, retries, timeouts, quotas,
cancellation, spans and logs. Runs start through the API with a fake producer."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from structlog.testing import capture_logs

from agentops_server.core.clock import utc_now
from agentops_server.core.config import Settings
from agentops_server.db.database import Database
from agentops_server.modules.llm.errors import (
    ProviderError,
    RateLimited,
    Timeout,
)
from agentops_server.modules.llm.mock import MockProvider
from agentops_server.modules.llm.types import LLMRequest, LLMResponse
from agentops_server.modules.runtime import runner
from agentops_server.modules.runtime.quotas import day_start
from agentops_server.modules.runtime.runner import _json_equal
from agentops_server.modules.runtime.tools import mock_search
from tests.executions.conftest import stored_blobs
from tests.runtime.definitions import FAKE_STRIPE, branch, definition, llm, tool
from tests.runtime.runs import (
    API,
    ScriptedProvider,
    Sleeps,
    create_workflow,
    events,
    execution_row,
    run,
    start_run,
)
from tests.tenants.conftest import Member

pytestmark = pytest.mark.usefixtures("producer")

RESEARCH = definition(
    llm("plan", "Plan research for: $query"),
    tool("search"),
    branch("check", then="fallback", otherwise="summarize"),
    tool("fallback", "template", args={"text": "No result for $query"}),
    llm("summarize", "Summarize: ${steps.search.output}"),
)


@pytest.fixture(autouse=True)
def _wipe_identity_rows(admin: AsyncConnection) -> None:
    """Every test here writes users and tenants; the admin fixture truncates them afterwards."""


async def _start(
    client: AsyncClient, owner: Member, body: dict[str, Any], run_input: Any = None
) -> str:
    created = await create_workflow(client, owner, body)
    data = await start_run(client, owner, created["id"], run_input or {"query": "agentops"})
    return str(data["id"])


async def _get(client: AsyncClient, owner: Member, execution_id: str) -> dict[str, Any]:
    response = await client.get(f"{API}/executions/{execution_id}", headers=owner.headers)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


def _shape(spans: list[dict[str, Any]]) -> list[tuple[str, str, int, str]]:
    return [(s["kind"], s["name"], s["attempt"], s["status"]) for s in spans]


async def test_happy_path_with_mock(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    item = await _get(client, owner, execution_id)
    spans = await events(client, owner, execution_id)
    assert _shape(spans) == [
        ("llm_call", "plan", 1, "ok"),
        ("tool_call", "search", 1, "ok"),
        ("agent_decision", "check", 1, "ok"),
        ("llm_call", "summarize", 1, "ok"),
    ]
    assert spans[0]["input"] == {"system": None, "prompt": "Plan research for: agentops"}
    assert spans[1]["input"] == {"query": "agentops"}
    assert spans[1]["output"] == mock_search("agentops")
    assert spans[2]["attributes"]["agentops.branch_target"] == "summarize"
    summarize = spans[3]
    assert summarize["input"]["prompt"].startswith('Summarize: {"count":2,"results":[{')
    assert item["output"] == summarize["output"]
    assert item["status"] == "COMPLETED"
    assert item["error_type"] is None
    assert item["started_at"] is not None
    assert item["ended_at"] is not None
    assert item["duration_ms"] >= 0
    llm_spans = [s for s in spans if s["kind"] == "llm_call"]
    assert item["input_tokens"] == sum(s["input_tokens"] for s in llm_spans)
    assert item["output_tokens"] == sum(s["output_tokens"] for s in llm_spans)
    assert item["total_tokens"] == item["input_tokens"] + item["output_tokens"] > 0
    assert Decimal(item["cost_usd"]) == sum(Decimal(s["cost_usd"]) for s in llm_spans) > 0
    assert item["cost_complete"] is True
    assert item["span_count"] == 4
    assert {s["cost_source"] for s in llm_spans} == {"computed"}
    assert {(s["provider"], s["model"]) for s in llm_spans} == {("mock", "mock-small")}


async def test_branch_other_way(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, RESEARCH, {"query": "nothing"})
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    spans = await events(client, owner, execution_id)
    # Steps run in list order from the target, so summarize still follows the fallback.
    assert [s["name"] for s in spans] == ["plan", "search", "check", "fallback", "summarize"]
    assert spans[2]["attributes"] == {
        "agentops.branch_target": "fallback",
        "agentops.branch_matched": True,
    }
    assert spans[3]["output"] == "No result for nothing"
    assert (await _get(client, owner, execution_id))["output"] == spans[4]["output"]


async def test_branch_on_missing_path_compares_null(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    body = definition(
        tool("search"),
        branch("check", then="yes", otherwise="no", path="steps.search.output.nope", equals=None),
        tool("yes", "template", args={"text": "missing is null"}),
        tool("no", "template", args={"text": "else step"}),
    )
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    # Steps run in list order from the target, so the else step after it runs too.
    assert (await _get(client, owner, execution_id))["output"] == "else step"
    spans = await events(client, owner, execution_id)
    assert [s["name"] for s in spans] == ["search", "check", "yes", "no"]


async def test_skipped_reference_fails_invalid_reference(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    body = definition(
        tool("search"),
        branch("check", then="skipped", otherwise="uses"),
        tool("skipped", "template", args={"text": "only when empty"}),
        tool("uses", "template", args={"text": "Got ${steps.skipped.output}"}),
    )
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    item = await _get(client, owner, execution_id)
    assert item["error_type"] == "invalid_reference"
    assert item["error_message"] == "invalid reference: steps.skipped.output"
    assert item["output"] is None
    assert [s["name"] for s in await events(client, owner, execution_id)] == ["search", "check"]
    row = await execution_row(admin, execution_id)
    assert row.ended_at is not None


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("${steps.search.output.count}", "2"),
        ("${steps.search.output.results.0.title}", "AgentOps overview"),
        # Text around it, since storage redaction rewrites a value that is JSON as a whole.
        (
            "got ${steps.search.output.results.1}",
            'got {"title":"Tracing agents","snippet":"Every step of a run is a span."}',
        ),
        ("$query and ${input.query}", "agentops and agentops"),
        ("cost $$5", "cost $5"),
    ],
)
async def test_template_rendering(
    client: AsyncClient,
    owner: Member,
    *,
    database: Database,
    test_settings: Settings,
    template: str,
    expected: str,
) -> None:
    body = definition(tool("search"), tool("show", "template", args={"text": template}))
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    assert (await _get(client, owner, execution_id))["output"] == expected


@pytest.mark.parametrize(
    "template",
    ["${steps.search.output.nope}", "${steps.search.output.results.9}"],
)
async def test_missing_key_in_template_fails(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    template: str,
) -> None:
    body = definition(tool("search"), tool("show", "template", args={"text": template}))
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    item = await _get(client, owner, execution_id)
    assert item["error_type"] == "invalid_reference"
    assert item["error_message"] == f"invalid reference: {template[2:-1]}"


async def test_missing_optional_input_in_template_fails(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    schema = {"properties": {"query": {"type": "string"}, "extra": {"type": "integer"}}}
    body = definition(tool("show", "template", args={"text": "$query $extra"}), input_schema=schema)
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_message"] == "invalid reference: extra"


async def test_retries_with_attempts_and_retry_spans(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    retry = {"max_attempts": 3, "backoff_s": 1.0}
    execution_id = await _start(client, owner, definition(llm(retry=retry)))
    provider = ScriptedProvider(RateLimited(), Timeout(), "third time")
    sleeps = Sleeps()
    status = await run(
        database, test_settings, owner, execution_id, registry={"mock": provider}, sleep=sleeps
    )
    assert status == "COMPLETED"
    spans = await events(client, owner, execution_id)
    assert _shape(spans) == [
        ("llm_call", "plan", 1, "error"),
        ("retry", "plan", 2, "ok"),
        ("llm_call", "plan", 2, "error"),
        ("retry", "plan", 3, "ok"),
        ("llm_call", "plan", 3, "ok"),
    ]
    assert [s["error_type"] for s in spans] == ["rate_limited", None, "timeout", None, None]
    assert spans[1]["attributes"]["agentops.error_type"] == "rate_limited"
    assert 0.5 <= sleeps.delays[0] <= 1.0
    assert 1.0 <= sleeps.delays[1] <= 2.0
    assert spans[3]["attributes"]["agentops.delay_s"] == round(sleeps.delays[1], 3)
    # Failed attempts carry no usage and cost nothing.
    assert (spans[0]["input_tokens"], spans[0]["cost_usd"]) == (0, "0.000000")
    item = await _get(client, owner, execution_id)
    assert item["output"] == "third time"
    assert item["span_count"] == 5
    assert item["total_tokens"] == 15
    assert item["cost_complete"] is True
    assert len(provider.requests) == 3


async def test_retry_after_raises_the_delay(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    retry = {"max_attempts": 2, "backoff_s": 0}
    execution_id = await _start(client, owner, definition(llm(retry=retry)))
    sleeps = Sleeps()
    provider = ScriptedProvider(RateLimited(retry_after_s=7.0), "ok")
    status = await run(
        database, test_settings, owner, execution_id, registry={"mock": provider}, sleep=sleeps
    )
    assert status == "COMPLETED"
    assert sleeps.delays == [7.0]


async def test_retries_exhausted_fail_with_last_kind(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    retry = {"max_attempts": 2, "backoff_s": 0}
    execution_id = await _start(client, owner, definition(llm(retry=retry)))
    provider = ScriptedProvider(Timeout(), ProviderError())
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "FAILED"
    )
    item = await _get(client, owner, execution_id)
    assert item["error_type"] == "provider_error"
    assert item["error_message"] == "Workflow run failed: provider_error"
    assert item["output"] is None


async def test_invalid_request_never_retries(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    body = definition(llm(prompt="[mock:invalid_request] $query", retry={"max_attempts": 5}))
    execution_id = await _start(client, owner, body)
    sleeps = Sleeps()
    assert await run(database, test_settings, owner, execution_id, sleep=sleeps) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "invalid_request"
    assert _shape(await events(client, owner, execution_id)) == [("llm_call", "plan", 1, "error")]
    assert sleeps.delays == []


async def test_kind_outside_on_does_not_retry(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    retry = {"max_attempts": 3, "on": ["timeout"]}
    execution_id = await _start(client, owner, definition(llm(retry=retry)))
    provider = ScriptedProvider(RateLimited(), "never reached")
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "FAILED"
    )
    assert (await _get(client, owner, execution_id))["error_type"] == "rate_limited"
    assert len(provider.requests) == 1


async def test_template_amplification_is_capped(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    body = definition(
        tool("t1", "template", args={"text": "$query" * 682}),
        tool("t2", "template", args={"text": "${steps.t1.output}" * 227}),
    )
    execution_id = await _start(client, owner, body, {"query": "a" * 100})
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "template_too_large"
    assert await events(client, owner, execution_id) == []


async def test_template_at_the_cap_renders(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    size = runner.MAX_RENDERED_CHARS
    body = definition(tool("t1", "template", args={"text": "$query" * 4}))
    execution_id = await _start(client, owner, body, {"query": "a" * (size // 4)})
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    assert len((await _get(client, owner, execution_id))["output"]) == size


async def _hang(request: LLMRequest) -> LLMResponse:
    await asyncio.sleep(30)
    raise AssertionError("not reached")


async def test_llm_step_timeout(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, definition(llm(timeout_s=1)))
    provider = ScriptedProvider(_hang)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "FAILED"
    )
    assert (await _get(client, owner, execution_id))["error_type"] == "timeout"
    spans = await events(client, owner, execution_id)
    assert [(s["error_type"], s["status"]) for s in spans] == [("timeout", "error")]
    assert 900 <= spans[0]["duration_ms"] < 5000
    assert provider.requests[0].timeout_s == 1


async def test_tool_step_timeout_retries(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def slow_once(tool_name: str, args: dict[str, str]) -> Any:
        calls.append(tool_name)
        if len(calls) == 1:
            await asyncio.sleep(30)
        return "fast"

    monkeypatch.setattr(runner, "run_tool", slow_once)
    body = definition(tool("search", timeout_s=1, retry={"max_attempts": 2, "backoff_s": 0}))
    execution_id = await _start(client, owner, body)
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    assert _shape(await events(client, owner, execution_id)) == [
        ("tool_call", "search", 1, "error"),
        ("retry", "search", 2, "ok"),
        ("tool_call", "search", 2, "ok"),
    ]


async def test_deadline_exceeded(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, definition(llm(timeout_s=30), deadline_s=1))
    provider = ScriptedProvider(_hang)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "FAILED"
    )
    item = await _get(client, owner, execution_id)
    assert item["error_type"] == "deadline_exceeded"
    assert 900 <= item["duration_ms"] < 5000


async def test_retry_delay_past_deadline_fails_at_once(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    retry = {"max_attempts": 2, "backoff_s": 30}
    execution_id = await _start(client, owner, definition(llm(retry=retry), deadline_s=10))
    sleeps = Sleeps()
    provider = ScriptedProvider(Timeout())
    status = await run(
        database, test_settings, owner, execution_id, registry={"mock": provider}, sleep=sleeps
    )
    assert status == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "deadline_exceeded"
    assert sleeps.delays == []


async def _cancel(client: AsyncClient, owner: Member, execution_id: str) -> None:
    response = await client.post(f"{API}/executions/{execution_id}/cancel", headers=owner.headers)
    assert response.status_code == 200, response.text


async def test_cancel_before_start(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    await _cancel(client, owner, execution_id)
    before = await execution_row(admin, execution_id)
    assert await run(database, test_settings, owner, execution_id) is None
    after = await execution_row(admin, execution_id)
    assert after == before
    assert after.status == "CANCELLED"
    assert after.started_at is None
    assert await events(client, owner, execution_id) == []


async def test_cancel_between_steps(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, RESEARCH)

    async def cancel_then_answer(request: LLMRequest) -> LLMResponse:
        await _cancel(client, owner, execution_id)
        return await MockProvider(1).complete(request)

    provider = ScriptedProvider(cancel_then_answer)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider}) is None
    )
    row = await execution_row(admin, execution_id)
    assert (row.status, row.error_type, row.output_enc) == ("CANCELLED", None, None)
    # The step that was in flight is kept, since it happened and may have cost money.
    assert _shape(await events(client, owner, execution_id)) == [("llm_call", "plan", 1, "ok")]
    assert row.total_tokens > 0


async def test_cancel_before_a_retry_attempt(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, definition(llm(retry={"max_attempts": 3})))

    async def cancel_then_fail(request: LLMRequest) -> LLMResponse:
        await _cancel(client, owner, execution_id)
        raise Timeout

    provider = ScriptedProvider(cancel_then_fail, "never")
    sleeps = Sleeps()
    assert (
        await run(
            database, test_settings, owner, execution_id, registry={"mock": provider}, sleep=sleeps
        )
        is None
    )
    assert len(provider.requests) == 1
    assert (await _get(client, owner, execution_id))["status"] == "CANCELLED"
    # No retry span and no backoff once the run is cancelled.
    assert _shape(await events(client, owner, execution_id)) == [("llm_call", "plan", 1, "error")]
    assert sleeps.delays == []


async def test_redelivery_is_a_no_op(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    before = await execution_row(admin, execution_id)
    assert await run(database, test_settings, owner, execution_id) is None
    assert await execution_row(admin, execution_id) == before
    assert len(await events(client, owner, execution_id)) == 4


async def test_redelivery_while_running_is_a_no_op(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, definition(llm()))
    nested: list[str | None] = []

    async def redeliver_then_answer(request: LLMRequest) -> LLMResponse:
        # The broker hands the message to a second worker while the first is mid step.
        if not nested:
            nested.append("started")
            nested.append(
                await run(database, test_settings, owner, execution_id, registry={"mock": provider})
            )
        return await MockProvider(1).complete(request)

    provider = ScriptedProvider(redeliver_then_answer, redeliver_then_answer)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "COMPLETED"
    )
    assert nested == ["started", None]
    assert len(provider.requests) == 1
    assert _shape(await events(client, owner, execution_id)) == [("llm_call", "plan", 1, "ok")]


async def test_cancel_during_last_attempt_keeps_cancelled(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, definition(llm()))

    async def cancel_then_answer(request: LLMRequest) -> LLMResponse:
        await _cancel(client, owner, execution_id)
        return await MockProvider(1).complete(request)

    provider = ScriptedProvider(cancel_then_answer)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider}) is None
    )
    row = await execution_row(admin, execution_id)
    assert (row.status, row.error_type, row.output_enc) == ("CANCELLED", None, None)


async def test_deleted_tenant_run_is_a_no_op(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    await admin.execute(
        text("UPDATE tenants SET deleted_at = now() WHERE id = :id"), {"id": owner.tenant_id}
    )
    await admin.commit()
    provider = ScriptedProvider()
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider}) is None
    )
    assert provider.requests == []
    row = await execution_row(admin, execution_id)
    assert (row.status, row.total_tokens) == ("PENDING", 0)


async def test_tenant_deleted_mid_run_stops(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    body = definition(llm("plan"), llm("draft", "Draft from ${steps.plan.output}"))
    execution_id = await _start(client, owner, body)

    async def delete_then_answer(request: LLMRequest) -> LLMResponse:
        await admin.execute(
            text("UPDATE tenants SET deleted_at = now() WHERE id = :id"), {"id": owner.tenant_id}
        )
        await admin.commit()
        return await MockProvider(1).complete(request)

    provider = ScriptedProvider(delete_then_answer)
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider}) is None
    )
    assert len(provider.requests) == 1


async def _quotas(client: AsyncClient, owner: Member, **quotas: Any) -> None:
    response = await client.patch(f"{API}/tenant", headers=owner.headers, json={"quotas": quotas})
    assert response.status_code == 200, response.text


async def test_quota_exceeded_before_a_later_llm_step(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    body = definition(llm("plan"), llm("draft", "Draft from ${steps.plan.output}"))
    execution_id = await _start(client, owner, body)
    await _quotas(client, owner, max_tokens_per_day=1)
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "quota_exceeded"
    assert [s["name"] for s in await events(client, owner, execution_id)] == ["plan"]


async def test_run_created_before_midnight_counts_against_today(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    body = definition(llm("plan"), llm("draft", "Draft from ${steps.plan.output}"), llm("third"))
    execution_id = await _start(client, owner, body)
    await _quotas(client, owner, max_tokens_per_day=1)
    await admin.execute(
        text("UPDATE executions SET created_at = :at WHERE id = :id"),
        {"at": day_start(utc_now()) - timedelta(minutes=1), "id": execution_id},
    )
    await admin.commit()
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "quota_exceeded"
    assert [s["name"] for s in await events(client, owner, execution_id)] == ["plan"]


async def test_quota_exceeded_at_start(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    execution_id = await _start(client, owner, definition(tool("search")))
    await _quotas(client, owner, max_cost_usd_per_day="0.01")
    await admin.execute(
        text("UPDATE executions SET cost_usd = 1 WHERE id = :id"), {"id": execution_id}
    )
    await admin.commit()
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "quota_exceeded"
    assert await events(client, owner, execution_id) == []


async def test_provider_removed_from_allowlist(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    patched = await client.patch(
        f"{API}/tenant", headers=owner.headers, json={"allowed_providers": ["mock", "anthropic"]}
    )
    assert patched.status_code == 200
    body = definition(tool("search"), llm("draft", "hi", provider="anthropic"))
    execution_id = await _start(client, owner, body)
    patched = await client.patch(
        f"{API}/tenant", headers=owner.headers, json={"allowed_providers": ["mock"]}
    )
    assert patched.status_code == 200
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "provider_not_allowed"
    assert [s["name"] for s in await events(client, owner, execution_id)] == ["search"]


async def test_provider_not_configured(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    patched = await client.patch(
        f"{API}/tenant", headers=owner.headers, json={"allowed_providers": ["mock", "anthropic"]}
    )
    assert patched.status_code == 200
    execution_id = await _start(client, owner, definition(llm(provider="anthropic")))
    assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "provider_not_configured"


async def test_spans_are_redacted_and_encrypted(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    admin: AsyncConnection,
) -> None:
    body = definition(llm("plan"), tool("echo", "template", args={"text": "${steps.plan.output}"}))
    execution_id = await _start(client, owner, body)
    provider = ScriptedProvider(f"leaked {FAKE_STRIPE}")
    status = await run(database, test_settings, owner, execution_id, registry={"mock": provider})
    assert status == "COMPLETED"
    spans = await events(client, owner, execution_id)
    assert FAKE_STRIPE not in repr(spans)
    assert "REDACTED" in spans[0]["output"]
    assert "REDACTED" in spans[1]["input"]["text"]
    item = await _get(client, owner, execution_id)
    assert FAKE_STRIPE not in item["output"]
    blobs = await stored_blobs(admin)
    assert FAKE_STRIPE.encode() not in blobs
    assert b"leaked" not in blobs


async def test_unknown_model_leaves_cost_incomplete(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, definition(llm(model="mock-unpriced")))
    provider = ScriptedProvider("ok")
    assert (
        await run(database, test_settings, owner, execution_id, registry={"mock": provider})
        == "COMPLETED"
    )
    item = await _get(client, owner, execution_id)
    assert item["cost_complete"] is False
    assert item["cost_usd"] is None
    span = (await events(client, owner, execution_id))[0]
    assert (span["cost_source"], span["cost_usd"]) == ("unknown_model", None)


async def test_logs_carry_no_prompt_or_secret(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(tool_name: str, args: dict[str, str]) -> Any:
        raise RuntimeError(f"tool broke on {args['query']} {FAKE_STRIPE}")

    monkeypatch.setattr(runner, "run_tool", boom)
    body = definition(llm("plan", "Secret plan for: $query"), tool("search"))
    execution_id = await _start(client, owner, body)
    with capture_logs() as logs:
        assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert logs == [
        {
            "event": "runtime_run_failed",
            "log_level": "error",
            "execution_id": execution_id,
            "error": "RuntimeError",
        }
    ]
    item = await _get(client, owner, execution_id)
    assert item["error_type"] == "internal_error"
    assert item["error_message"] == "Workflow run failed: internal_error"


async def test_load_failure_is_internal_error(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("cannot load")

    monkeypatch.setattr(runner, "_load", broken)
    execution_id = await _start(client, owner, RESEARCH)
    with capture_logs() as logs:
        assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert [entry["event"] for entry in logs] == ["runtime_run_failed"]
    item = await _get(client, owner, execution_id)
    assert (item["error_type"], item["error_message"]) == ("internal_error", None)


async def test_failed_terminal_write_is_logged(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("database gone")

    monkeypatch.setattr(runner, "_load", broken)
    monkeypatch.setattr(runner, "_finish", broken)
    execution_id = await _start(client, owner, RESEARCH)
    with capture_logs() as logs:
        assert await run(database, test_settings, owner, execution_id) is None
    assert [entry["event"] for entry in logs] == ["runtime_run_failed", "runtime_finish_failed"]
    assert (await _get(client, owner, execution_id))["status"] == "RUNNING"


async def test_happy_path_logs_nothing(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    with capture_logs() as logs:
        assert await run(database, test_settings, owner, execution_id) == "COMPLETED"
    assert logs == []


async def test_other_tenant_cannot_run_the_execution(
    client: AsyncClient, owner: Member, database: Database, test_settings: Settings
) -> None:
    execution_id = await _start(client, owner, RESEARCH)
    stranger = Member("x", "x", str(UUID(int=1)), {}, "")
    assert await run(database, test_settings, stranger, execution_id) is None
    assert (await _get(client, owner, execution_id))["status"] == "PENDING"


def test_json_equality() -> None:
    assert _json_equal(1, 1.0)
    assert _json_equal(None, None)
    assert _json_equal("a", "a")
    assert not _json_equal(True, 1)
    assert not _json_equal(1, True)
    assert not _json_equal(0, False)
    assert not _json_equal("1", 1)
    assert not _json_equal({}, None)
    assert _json_equal(False, False)


def test_mock_search_is_deterministic() -> None:
    assert mock_search("nothing") == {"count": 0, "results": []}
    assert mock_search("  AgentOps ")["count"] == 2
    fallback = mock_search("something else")
    assert fallback == mock_search("Something   else")
    assert 1 <= fallback["count"] <= 3
    assert "something" not in repr(fallback).lower()


async def test_timeout_error_outside_the_deadline_is_internal(
    client: AsyncClient,
    owner: Member,
    database: Database,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stalled(*args: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(runner, "usage", stalled)
    execution_id = await _start(client, owner, RESEARCH)
    with capture_logs():
        assert await run(database, test_settings, owner, execution_id) == "FAILED"
    assert (await _get(client, owner, execution_id))["error_type"] == "internal_error"
