"""Deterministic provider for tests and the demo: no I/O, no sleep."""

import hashlib
import json
from typing import Final

from agentops_server.modules.llm.errors import (
    InvalidRequest,
    LLMError,
    ProviderError,
    RateLimited,
    Timeout,
)
from agentops_server.modules.llm.types import LLMRequest, LLMResponse

MODELS: Final = frozenset({"mock-small", "mock-large"})
MARKERS: Final[dict[str, type[LLMError]]] = {
    "[mock:rate_limited]": RateLimited,
    "[mock:timeout]": Timeout,
    "[mock:provider_error]": ProviderError,
    "[mock:invalid_request]": InvalidRequest,
}
_WORDS: Final = (
    "agents",
    "plan",
    "tools",
    "observe",
    "results",
    "retry",
    "steps",
    "trace",
    "spans",
    "cost",
    "tokens",
    "model",
    "answer",
    "summary",
    "context",
    "latency",
)


class MockProvider:
    name: Final = "mock"

    def __init__(self, seed: int) -> None:
        self._seed = seed

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if request.model not in MODELS:
            raise InvalidRequest
        texts = [request.system or "", *(m.content for m in request.messages)]
        for marker, error in MARKERS.items():
            if any(marker in text for text in texts):
                raise error
        payload = [self._seed, request.model, request.system]
        payload += [[m.role, m.content] for m in request.messages]
        digest = hashlib.sha256(json.dumps(payload).encode()).digest()
        words = [_WORDS[b % len(_WORDS)] for b in digest[2 : 6 + digest[0] % 10]]
        truncated = len(words) > request.max_tokens
        words = words[: request.max_tokens]
        text = " ".join(words).capitalize() + "."
        return LLMResponse(
            provider=self.name,
            model=request.model,
            text=text,
            input_tokens=sum(len(t.split()) for t in texts),
            output_tokens=len(words),
            latency_ms=20 + int.from_bytes(digest[:2]) % 480,
            finish_reason="length" if truncated else "stop",
        )
