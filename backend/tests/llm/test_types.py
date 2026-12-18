import json
from typing import Any

import pytest
from pydantic import ValidationError

from agentops_server.modules.llm.types import LLMRequest, LLMResponse, Message
from tests.llm.conftest import make_request

ONE = (Message(role="user", content="hi"),)


def test_request_defaults() -> None:
    request = make_request()
    assert (request.max_tokens, request.temperature, request.timeout_s) == (1024, None, 30)
    assert request.system is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": ""},
        {"model": "m" * 129},
        {"model": "gpt\n4"},
        {"messages": ()},
        {"messages": ONE * 101},
        {"max_tokens": 0},
        {"max_tokens": 32769},
        {"temperature": -0.1},
        {"temperature": 2.1},
        {"temperature": float("nan")},
        {"timeout_s": 0.5},
        {"timeout_s": 301},
        {"stream": True},
    ],
)
def test_invalid_requests_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_request(**overrides)


def test_unencodable_prompts_are_rejected() -> None:
    lone = json.loads('"a prompt \\udc80"')
    with pytest.raises(ValidationError):
        Message(role="user", content=lone)
    with pytest.raises(ValidationError):
        make_request(system=lone)


def test_request_bounds_are_inclusive() -> None:
    request = make_request(
        model="m" * 128, messages=ONE * 100, max_tokens=32768, temperature=2, timeout_s=300
    )
    assert len(request.messages) == 100


@pytest.mark.parametrize("role", ["system", "tool", ""])
def test_message_role_is_user_or_assistant(role: str) -> None:
    with pytest.raises(ValidationError):
        Message(role=role, content="x")


def test_request_is_frozen_and_hides_prompts_from_repr() -> None:
    request = make_request(system="secret system prompt")
    with pytest.raises(ValidationError):
        request.model = "other"  # type: ignore[misc]
    assert "secret system prompt" not in repr(request)
    assert "hello there" not in repr(request)


def test_response_validation() -> None:
    values: dict[str, Any] = {
        "provider": "openai",
        "model": "gpt",
        "text": "the answer",
        "input_tokens": 1,
        "output_tokens": 2,
        "latency_ms": 3,
        "finish_reason": None,
    }
    assert "the answer" not in repr(LLMResponse(**values))
    for field in ("input_tokens", "output_tokens", "latency_ms"):
        with pytest.raises(ValidationError):
            LLMResponse(**(values | {field: -1}))
    for field, value in [
        ("input_tokens", 10**8 + 1),
        ("output_tokens", 10**8 + 1),
        ("latency_ms", 2**31),
        ("model", "m" * 129),
        ("model", ""),
    ]:
        with pytest.raises(ValidationError):
            LLMResponse(**(values | {field: value}))
    with pytest.raises(ValidationError):
        LLMRequest.model_validate({"model": "m", "messages": [{"role": "user"}]})
