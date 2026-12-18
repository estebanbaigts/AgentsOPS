"""HTTP providers: OpenAI compatible chat completions and the Anthropic Messages API.

Base URLs and keys come from server settings only; tenant input reaches the JSON body only.
"""

import asyncio
import json
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Final

import httpx
from pydantic import BaseModel, Field, SecretStr, ValidationError

from agentops_server.modules.executions.schemas import Tokens
from agentops_server.modules.llm.errors import (
    InvalidRequest,
    LLMError,
    ProviderError,
    RateLimited,
    Timeout,
)
from agentops_server.modules.llm.types import LLMRequest, LLMResponse

MAX_BODY_BYTES: Final = 4 * 1024 * 1024
CONNECT_TIMEOUT_S: Final = 5.0
MAX_RETRY_AFTER_S: Final = 300.0
ANTHROPIC_VERSION: Final = "2023-06-01"
_SECONDS: Final = re.compile(r"[0-9]{1,16}")
_INVALID: Final = frozenset({400, 404, 413, 422})
_TIMEOUT: Final = frozenset({408, 504})
_IDENTITY: Final = {"accept-encoding": "identity"}


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Delay seconds or an HTTP date, capped at 300 s; anything else is None."""
    if not value:
        return None
    value = value.strip()
    if _SECONDS.fullmatch(value):
        return min(float(value), MAX_RETRY_AFTER_S)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delay = (when - (now or datetime.now(UTC))).total_seconds()
    return min(max(delay, 0.0), MAX_RETRY_AFTER_S)


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    # The total deadline is enforced per request with asyncio.timeout.
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        verify=True,
        timeout=httpx.Timeout(MAX_RETRY_AFTER_S, connect=CONNECT_TIMEOUT_S),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
    )


async def _read_capped(response: httpx.Response) -> bytes:
    # The cap counts decoded bytes, so a compressed body could expand far past it first.
    if response.headers.get("content-encoding", "").lower() not in {"", "identity"}:
        if response.is_success:
            raise ProviderError
        # An error status still maps to its kind; only the unread body's code is lost.
        raise _status_error(response, b"")
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ProviderError
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise ProviderError
    return bytes(body)


def _error_code(body: bytes) -> str | None:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError, RecursionError):
        return None
    if not isinstance(error, dict):
        return None
    code = error.get("type") or error.get("code")
    return code if isinstance(code, str) else None


def _status_error(response: httpx.Response, body: bytes) -> LLMError:
    status, code = response.status_code, _error_code(body)
    if status == 429:
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        return RateLimited(retry_after_s=retry_after, code=code)
    if status in _TIMEOUT:
        return Timeout(code=code)
    if status in _INVALID:
        return InvalidRequest(code=code)
    # 401, 403, other 4xx, 3xx (redirects are not followed) and 5xx, 529 included.
    return ProviderError(code=code)


class HTTPProvider:
    """One shared client per provider, closed with the app."""

    path: ClassVar[str]

    def __init__(
        self,
        base_url: str,
        api_key: SecretStr,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + self.path
        self._api_key = api_key
        self._client = new_client(transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(
        self, request: LLMRequest, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[bytes, int]:
        if self._client.is_closed:
            raise ProviderError
        started = time.monotonic()
        try:
            async with asyncio.timeout(request.timeout_s):
                async with self._client.stream(
                    "POST", self._url, json=body, headers=headers | _IDENTITY
                ) as response:
                    raw = await _read_capped(response)
                    if not 200 <= response.status_code < 300:
                        raise _status_error(response, raw)
        except (TimeoutError, httpx.TimeoutException):
            raise Timeout from None
        except httpx.HTTPError:
            raise ProviderError from None
        return raw, int((time.monotonic() - started) * 1000)


class _OpenAIMessage(BaseModel):
    content: str | None


class _OpenAIChoice(BaseModel):
    message: _OpenAIMessage
    finish_reason: str | None = None


class _OpenAIUsage(BaseModel):
    prompt_tokens: Tokens
    completion_tokens: Tokens


class _OpenAIResponse(BaseModel):
    model: str
    choices: list[_OpenAIChoice] = Field(min_length=1)
    usage: _OpenAIUsage


class OpenAICompatibleProvider(HTTPProvider):
    path = "/chat/completions"

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: SecretStr,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(base_url, api_key, transport)
        self.name = name

    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self._api_key.get_secret_value()}"}

    async def complete(self, request: LLMRequest) -> LLMResponse:
        messages = (
            [{"role": "system", "content": request.system}] if request.system is not None else []
        )
        messages += [{"role": m.role, "content": m.content} for m in request.messages]
        body: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "max_tokens": request.max_tokens,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        raw, latency_ms = await self._post(request, body, self._headers())
        try:
            parsed = _OpenAIResponse.model_validate_json(raw)
            choice = parsed.choices[0]
            return LLMResponse(
                provider=self.name,
                model=parsed.model,
                text=choice.message.content or "",
                input_tokens=parsed.usage.prompt_tokens,
                output_tokens=parsed.usage.completion_tokens,
                latency_ms=latency_ms,
                finish_reason=choice.finish_reason,
            )
        except ValidationError:
            raise ProviderError from None


class _AnthropicBlock(BaseModel):
    type: str
    text: str | None = None


class _AnthropicUsage(BaseModel):
    input_tokens: Tokens
    output_tokens: Tokens


class _AnthropicResponse(BaseModel):
    model: str
    content: list[_AnthropicBlock]
    usage: _AnthropicUsage
    stop_reason: str | None = None


class AnthropicProvider(HTTPProvider):
    name: Final = "anthropic"
    path = "/v1/messages"

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key.get_secret_value(),
            "anthropic-version": ANTHROPIC_VERSION,
        }

    async def complete(self, request: LLMRequest) -> LLMResponse:
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        }
        if request.system is not None:
            body["system"] = request.system
        if request.temperature is not None:
            body["temperature"] = request.temperature
        raw, latency_ms = await self._post(request, body, self._headers())
        try:
            parsed = _AnthropicResponse.model_validate_json(raw)
            return LLMResponse(
                provider=self.name,
                model=parsed.model,
                text="".join(b.text or "" for b in parsed.content if b.type == "text"),
                input_tokens=parsed.usage.input_tokens,
                output_tokens=parsed.usage.output_tokens,
                latency_ms=latency_ms,
                finish_reason=parsed.stop_reason,
            )
        except ValidationError:
            raise ProviderError from None
