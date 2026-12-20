"""The v1 definition schema on its own: shapes, limits, references and branch targets."""

from typing import Any

import pytest
from pydantic import ValidationError

from agentops_server.modules.runtime.definition import (
    MAX_DEFINITION_BYTES,
    WorkflowDefinition,
    stored,
)
from tests.runtime.definitions import (
    FAKE_STRIPE,
    FAKE_STRIPE_LOWER,
    branch,
    definition,
    llm,
    tool,
)

ARCHITECTURE_EXAMPLE = {
    "deadline_s": 120,
    "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
    "steps": [
        llm(
            timeout_s=30,
            retry={
                "max_attempts": 3,
                "backoff_s": 1.0,
                "on": ["rate_limited", "timeout", "provider_error"],
            },
        ),
        tool(timeout_s=10),
        branch(then="fallback", otherwise="summarize"),
        tool("fallback", "template"),
        llm("summarize", "Summarize ${steps.search.output} for ${steps.plan.output}"),
    ],
}


def _errors(data: Any) -> list[tuple[tuple[Any, ...], str]]:
    with pytest.raises(ValidationError) as caught:
        WorkflowDefinition.model_validate(data)
    return [(tuple(err["loc"]), err["msg"]) for err in caught.value.errors()]


def _refused(data: Any, needle: str) -> None:
    errors = _errors(data)
    assert any(needle in f"{'.'.join(map(str, loc))} {msg}" for loc, msg in errors), errors


def test_architecture_example() -> None:
    parsed = WorkflowDefinition.model_validate(ARCHITECTURE_EXAMPLE)
    assert [step.id for step in parsed.steps] == [
        "plan",
        "search",
        "check",
        "fallback",
        "summarize",
    ]
    value = stored(parsed)
    assert value["steps"][2]["if"] == {"path": "steps.search.output.count", "equals": 0}
    assert value["steps"][2]["else"] == "summarize"
    assert WorkflowDefinition.model_validate(value) == parsed


def test_defaults() -> None:
    value = stored(
        WorkflowDefinition.model_validate(
            {"steps": [llm(prompt="hi"), tool("t", args={"query": "q"})]}
        )
    )
    assert value["deadline_s"] == 120
    assert value["input_schema"] == {"type": "object", "properties": {}, "required": []}
    plan, search = value["steps"]
    retry = {
        "max_attempts": 1,
        "backoff_s": 1.0,
        "on": ["rate_limited", "timeout", "provider_error"],
    }
    assert (plan["max_tokens"], plan["timeout_s"], plan["retry"]) == (1024, 30, retry)
    assert (plan["temperature"], plan["system_template"]) == (None, None)
    assert (search["timeout_s"], search["retry"]) == (10, retry)


@pytest.mark.parametrize(
    "data",
    [
        definition(llm(prompt="Costs $$5 for ${query} and ${input.query}")),
        definition(llm(system_template="", temperature=0, max_tokens=32768, timeout_s=300)),
        definition(llm(temperature=2, retry={"max_attempts": 5, "backoff_s": 0, "on": []})),
        definition(llm(retry={"backoff_s": 30, "on": ["timeout"]}), deadline_s=600),
        definition(tool(), branch(then="yes", otherwise="yes", equals=None), llm("yes")),
        definition(tool(), branch(equals="none"), llm("yes"), llm("no")),
        definition(tool(), branch(equals=True), llm("yes"), llm("no")),
        definition(branch(path="input.query", equals="x"), llm("yes"), llm("no")),
        definition(branch(path="query", equals="x"), llm("yes"), llm("no")),
        definition(tool(), branch(path="steps.search.output"), llm("yes"), llm("no")),
        definition(tool(timeout_s=60, args={"query": "q" * 4096})),
        definition(llm(prompt="p" * 16384, system_template="s" * 16384)),
        definition(llm(prompt="line one\nline\ttwo\r\n")),
        definition(llm(prompt="Hi $query\u212a")),
        definition(*(llm(f"s{n}", "hi") for n in range(50))),
        {"steps": [llm(prompt="no input")], "deadline_s": 1},
        {
            "input_schema": {
                "properties": {f"p{n}": {"type": "integer"} for n in range(32)},
                "required": [f"p{n}" for n in range(32)],
            },
            "steps": [llm(prompt="$p0 $p31")],
        },
    ],
)
def test_accepts(data: dict[str, Any]) -> None:
    WorkflowDefinition.model_validate(data)


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({}, "steps"),
        ({"steps": []}, "steps"),
        (definition(*(llm(f"s{n}", "hi") for n in range(51))), "steps"),
        (definition(deadline_s=0), "deadline_s"),
        (definition(deadline_s=601), "deadline_s"),
        (definition(deadline_s="120"), "deadline_s"),
        (definition(deadline_s=120.0), "deadline_s"),
        (definition(deadline_s=True), "deadline_s"),
        (definition(base_url="https://example.com"), "base_url"),
        ({"steps": "plan"}, "steps"),
        ([llm()], "dict"),
        (definition({"id": "x", "type": "http"}), "steps.0"),
        (definition(llm(api_key="k")), "steps.0.llm"),
        (definition(llm(base_url="https://example.com")), "steps.0.llm"),
    ],
)
def test_refuses_shapes(data: Any, needle: str) -> None:
    _refused(data, needle)


@pytest.mark.parametrize(
    ("step", "field"),
    [
        (llm("Plan"), "id"),
        (llm("1plan"), "id"),
        (llm("p" * 33), "id"),
        (llm("a-b"), "id"),
        (llm(provider="Mock"), "provider"),
        (llm(provider=""), "provider"),
        (llm(provider="a/b"), "provider"),
        (llm(model=""), "model"),
        (llm(model="m" * 129), "model"),
        (llm(model="bad\nmodel"), "model"),
        (llm(prompt=""), "prompt_template"),
        (llm(prompt="p" * 16385), "prompt_template"),
        (llm(prompt="nul\x00byte"), "prompt_template"),
        (llm(prompt="bidi\u202eoverride"), "prompt_template"),
        (llm(system_template="s" * 16385), "system_template"),
        (llm(max_tokens=0), "max_tokens"),
        (llm(max_tokens=32769), "max_tokens"),
        (llm(temperature=-0.1), "temperature"),
        (llm(temperature=2.1), "temperature"),
        (llm(temperature=float("nan")), "temperature"),
        (llm(timeout_s=0), "timeout_s"),
        (llm(timeout_s=301), "timeout_s"),
        (llm(retry={"max_attempts": 0}), "max_attempts"),
        (llm(retry={"max_attempts": 6}), "max_attempts"),
        (llm(retry={"backoff_s": -1}), "backoff_s"),
        (llm(retry={"backoff_s": 31}), "backoff_s"),
        (llm(retry={"on": ["invalid_request"]}), "retry.on.0"),
        (llm(retry={"on": ["timeout", "timeout"]}), "retry.on must not repeat"),
        (llm(retry={"jitter": True}), "retry.jitter"),
        (tool(tool_name="calculator"), "tool"),
        (tool(tool_name="json_extract"), "tool"),
        (tool(args={}), "mock_search takes exactly the args ['query']"),
        (tool(args={"query": "q", "limit": "5"}), "args takes only the names"),
        (tool(args={"text": "q"}), "mock_search takes exactly"),
        (tool(tool_name="template", args={"query": "q"}), "template takes exactly the args"),
        (tool(args={"query": 1}), "args.query"),
        (tool(args={"query": "q" * 4097}), "args.query"),
        (tool(timeout_s=0), "timeout_s"),
        (tool(timeout_s=61), "timeout_s"),
        (tool(args=["query"]), "args"),
    ],
)
def test_refuses_step_fields(step: dict[str, Any], field: str) -> None:
    _refused(definition(step), field)


@pytest.mark.parametrize(
    ("steps", "needle"),
    [
        ([llm("input")], "steps[0].id: input and steps are reserved"),
        ([llm("steps")], "steps[0].id: input and steps are reserved"),
        ([llm("a"), tool("a")], "steps[1].id: step ids must be unique"),
        ([tool(), branch(then="check"), llm("no")], "steps[1].then: must name a step after"),
        ([tool(), llm("yes"), branch(), llm("no")], "steps[2].then: must name a step after"),
        ([tool(), branch(then="missing"), llm("no")], "steps[1].then: must name a step after"),
        ([tool(), branch(otherwise="search"), llm("yes")], "steps[1].else: must name a step"),
        ([tool(), branch(path="steps.later.x"), llm("yes"), llm("no"), tool("later")], "if.path"),
        ([tool(), branch(path="steps.check"), llm("yes"), llm("no")], "steps[1].if.path"),
        ([tool(), branch(path="steps.search.count"), llm("yes"), llm("no")], "steps[1].if.path"),
        ([tool(), branch(path="input.missing"), llm("yes"), llm("no")], "steps[1].if.path"),
        ([tool(), branch(path="query.x"), llm("yes"), llm("no")], "steps[1].if.path"),
        ([tool(), branch(path="steps"), llm("yes"), llm("no")], "steps[1].if.path"),
        ([tool(), branch(path="Steps.search"), llm("yes"), llm("no")], "path"),
        ([tool(), branch(path="steps..x"), llm("yes"), llm("no")], "path"),
        ([tool(), branch(equals={"a": 1}), llm("yes"), llm("no")], "equals"),
        ([tool(), branch(equals=[1]), llm("yes"), llm("no")], "equals"),
        ([tool(), branch(equals=1.5), llm("yes"), llm("no")], "equals"),
        ([tool(), branch(retry={}), llm("yes"), llm("no")], "steps.1.branch"),
        ([tool(), branch(timeout_s=5), llm("yes"), llm("no")], "steps.1.branch"),
        ([{**branch(), "if": {"path": "input.query"}}, llm("yes"), llm("no")], "equals"),
    ],
)
def test_refuses_structure(steps: list[dict[str, Any]], needle: str) -> None:
    _refused(definition(*steps), needle)


@pytest.mark.parametrize(
    ("prompt", "message"),
    [
        ("costs $", "invalid placeholder"),
        ("costs $5", "invalid placeholder"),
        ("open ${ brace", "invalid placeholder"),
        ("${query", "invalid placeholder"),
        ("hello $missing", "references an unknown input or a later step"),
        ("hello $query.first", "references an unknown input or a later step"),
        ("hello ${input}", "references an unknown input or a later step"),
        ("hello ${steps}", "references an unknown input or a later step"),
        ("hello ${steps.nope.text}", "references an unknown input or a later step"),
        ("hello ${steps.later.text}", "references an unknown input or a later step"),
        ("hello ${steps.second.text}", "references an unknown input or a later step"),
        # The runner only reads steps.<id>.output, so anything else must fail at creation.
        ("hello ${steps.first}", "references an unknown input or a later step"),
        ("hello ${steps.first.count}", "references an unknown input or a later step"),
        ("hello ${steps.first.input}", "references an unknown input or a later step"),
    ],
)
def test_template_references(prompt: str, message: str) -> None:
    steps = [llm("first", "fine $query"), llm("second", prompt), llm("later", "fine")]
    _refused(definition(*steps), f"steps[1].prompt_template: {message}")


def test_template_references_in_system_and_args() -> None:
    unknown = "references an unknown input"
    _refused(definition(llm(system_template="$nope")), f"steps[0].system_template: {unknown}")
    _refused(definition(tool(args={"query": "${steps.search.x}"})), f"args.query: {unknown}")
    _refused(definition(tool(args={"query": "$"})), "steps[0].args.query: invalid placeholder")


def test_errors_never_echo_the_value() -> None:
    secret_ref = FAKE_STRIPE
    errors = _errors(definition(llm(prompt=f"${{{secret_ref}}}")))
    assert secret_ref not in repr(errors)


@pytest.mark.parametrize(
    ("schema", "needle"),
    [
        ({"type": "array"}, "input_schema.type"),
        ({"properties": {f"p{n}": {"type": "string"} for n in range(33)}}, "properties"),
        ({"properties": {"Bad": {"type": "string"}}}, "properties must map"),
        ({"properties": {"q": {"type": "array"}}}, "properties must map"),
        ({"properties": {"q": {"type": "object"}}}, "properties must map"),
        ({"properties": {"q": {"type": "string", "enum": ["a"]}}}, "properties must map"),
        ({"properties": {"input": {"type": "string"}}}, "must not be named input or steps"),
        ({"properties": {"steps": {"type": "string"}}}, "must not be named input or steps"),
        ({"properties": {}, "required": ["q"]}, "required must name declared properties"),
        ({"properties": {"q": {"type": "string"}}, "required": ["q", "q"]}, "must not repeat"),
        ({"properties": {}, "$schema": "x"}, "input_schema"),
    ],
)
def test_input_schema(schema: dict[str, Any], needle: str) -> None:
    _refused({"input_schema": schema, "steps": [llm(prompt="hi")]}, needle)


def test_size_cap() -> None:
    prompt = "p" * 16000
    at_cap = definition(*(llm(f"s{n}", prompt) for n in range(5)))
    _refused(at_cap, f"definition must be at most {MAX_DEFINITION_BYTES} bytes")
    _refused({"steps": [llm()], "pad": "x" * MAX_DEFINITION_BYTES}, "at most")


def test_lone_surrogate_refused() -> None:
    _refused(definition(llm(prompt="bad \ud800")), "UTF-8")


@pytest.mark.parametrize(
    "data",
    [
        definition({**llm(), "type": FAKE_STRIPE}),
        definition(tool(args={"query": "q", FAKE_STRIPE: 1})),
        {"input_schema": {"properties": {FAKE_STRIPE: {}}}},
        {"input_schema": {"properties": {FAKE_STRIPE_LOWER: {"type": "x"}}}},
    ],
)
def test_errors_never_echo_client_keys(data: dict[str, Any]) -> None:
    errors = repr(_errors({"steps": [llm(prompt="hi")], **data}))
    assert "sk_live_" not in errors, errors


@pytest.mark.parametrize(
    "data",
    [
        {"input_schema": {"properties": {f"p{n}": 1 for n in range(5000)}}},
        {"input_schema": {"properties": {f"P{n}": {"type": "string"} for n in range(5000)}}},
        definition(tool(args={f"k{n}": 1 for n in range(5000)})),
        definition(llm(retry={"on": [1] * 15000})),
    ],
)
def test_bad_entries_give_one_error(data: dict[str, Any]) -> None:
    assert len(_errors({"steps": [llm(prompt="hi")], **data})) == 1


@pytest.mark.parametrize(
    "steps",
    [
        [llm(), llm("b", "${steps.plan.__class__.__init__.__globals__}")],
        [llm(), llm("b", "${steps.plan._private}")],
        [tool(), branch(path="steps.search.__class__"), llm("yes"), llm("no")],
        [tool(), branch(path="steps.search._x"), llm("yes"), llm("no")],
    ],
)
def test_underscore_segments_refused(steps: list[dict[str, Any]]) -> None:
    _errors(definition(*steps))
