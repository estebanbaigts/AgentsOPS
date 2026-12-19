"""Builders for workflow definitions, shared by the definition and route tests."""

from typing import Any

# Fake Stripe keys, split so secret scanners on the git host skip them.
FAKE_STRIPE = "sk_" + "live_FAKEfakeFAKEfake0123456789"
FAKE_STRIPE_LOWER = "sk_" + "live_fakefakefake0123"
SHORT_STRIPE = "sk_" + "live_abcd1234efgh5678"


def llm(step_id: str = "plan", prompt: str = "Plan for $query", **fields: Any) -> dict[str, Any]:
    return {
        "id": step_id,
        "type": "llm",
        "provider": "mock",
        "model": "mock-small",
        "prompt_template": prompt,
        **fields,
    }


def tool(step_id: str = "search", tool_name: str = "mock_search", **fields: Any) -> dict[str, Any]:
    args = {"query": "$query"} if tool_name == "mock_search" else {"text": "$query"}
    return {"id": step_id, "type": "tool", "tool": tool_name, "args": args, **fields}


def branch(
    step_id: str = "check",
    then: str = "yes",
    otherwise: str = "no",
    path: str = "steps.search.output.count",
    equals: Any = 0,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "id": step_id,
        "type": "branch",
        "if": {"path": path, "equals": equals},
        "then": then,
        "else": otherwise,
        **fields,
    }


def definition(*steps: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "input_schema": {"properties": {"query": {"type": "string"}}, "required": ["query"]},
        "steps": list(steps) or [llm()],
        **fields,
    }
