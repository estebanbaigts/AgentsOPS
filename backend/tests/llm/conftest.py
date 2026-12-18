"""Helpers for provider tests: every HTTP call goes to an httpx.MockTransport."""

from collections.abc import Callable, Coroutine
from typing import Any

import httpx
from pydantic import SecretStr

from agentops_server.modules.llm.providers import AnthropicProvider, OpenAICompatibleProvider
from agentops_server.modules.llm.types import LLMRequest, Message

KEY = "sk-proj-LEAKCHECK" + "Zq9Xw7" * 6
type Handler = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


def make_request(**overrides: Any) -> LLMRequest:
    values: dict[str, Any] = {
        "model": "mock-small",
        "messages": (Message(role="user", content="hello there"),),
    }
    return LLMRequest(**(values | overrides))


def openai(
    handler: Handler, base_url: str = "https://api.openai.com/v1"
) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "openai", base_url, SecretStr(KEY), httpx.MockTransport(handler)
    )


def anthropic(handler: Handler) -> AnthropicProvider:
    return AnthropicProvider(
        "https://api.anthropic.com", SecretStr(KEY), httpx.MockTransport(handler)
    )


def openai_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-1",
        "model": "gpt-5.5-2026-01-01",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hi!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }
    return body | overrides


def anthropic_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [
            {"type": "text", "text": "Hello"},
            {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
            {"type": "text", "text": " world"},
        ],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 9, "output_tokens": 2},
    }
    return body | overrides
