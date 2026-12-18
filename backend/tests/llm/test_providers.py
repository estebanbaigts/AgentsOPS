import asyncio
import gzip
import io
import json
import logging
import ssl
import time
import traceback
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
import structlog

from agentops_server.core.logging import configure_logging
from agentops_server.modules.llm.errors import (
    InvalidRequest,
    LLMError,
    ProviderError,
    RateLimited,
    Timeout,
)
from agentops_server.modules.llm.providers import MAX_BODY_BYTES, new_client, parse_retry_after
from agentops_server.modules.llm.types import LLMProvider, Message
from tests.llm.conftest import (
    KEY,
    anthropic,
    anthropic_body,
    make_request,
    openai,
    openai_body,
)

EXPECTED_HEADERS = {
    "host",
    "accept",
    "accept-encoding",
    "connection",
    "user-agent",
    "content-length",
    "content-type",
}


class Recorder:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    @property
    def body(self) -> Any:
        return json.loads(self.requests[-1].content)


async def test_openai_request_shape_and_parsing() -> None:
    recorder = Recorder(httpx.Response(200, json=openai_body()))
    request = make_request(
        model="gpt-5.5",
        system="be brief",
        messages=(Message(role="user", content="hi"), Message(role="assistant", content="yo")),
        max_tokens=50,
        temperature=0.2,
    )
    response = await openai(recorder).complete(request)
    [sent] = recorder.requests
    assert sent.method == "POST"
    assert str(sent.url) == "https://api.openai.com/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert set(sent.headers) == EXPECTED_HEADERS | {"authorization"}
    assert recorder.body == {
        "model": "gpt-5.5",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ],
        "max_tokens": 50,
        "temperature": 0.2,
    }
    assert response.provider == "openai"
    assert response.model == "gpt-5.5-2026-01-01"
    assert (response.text, response.finish_reason) == ("Hi!", "stop")
    assert (response.input_tokens, response.output_tokens) == (12, 3)
    assert response.latency_ms >= 0


async def test_openai_optional_fields_are_omitted_and_null_content_is_empty() -> None:
    choice = {"message": {"role": "assistant", "content": None}, "finish_reason": None}
    recorder = Recorder(httpx.Response(200, json=openai_body(choices=[choice])))
    provider = openai(recorder, base_url="http://localhost:11434/v1/")
    response = await provider.complete(make_request())
    assert str(recorder.requests[0].url) == "http://localhost:11434/v1/chat/completions"
    assert recorder.body == {
        "model": "mock-small",
        "messages": [{"role": "user", "content": "hello there"}],
        "max_tokens": 1024,
    }
    assert (response.text, response.finish_reason) == ("", None)


async def test_openai_reports_its_configured_system() -> None:
    recorder = Recorder(httpx.Response(200, json=openai_body()))
    provider = openai(recorder)
    provider.name = "groq"
    assert (await provider.complete(make_request())).provider == "groq"


async def test_anthropic_request_shape_and_parsing() -> None:
    recorder = Recorder(httpx.Response(200, json=anthropic_body()))
    request = make_request(model="claude-haiku-5-5", system="sys", temperature=1.0)
    response = await anthropic(recorder).complete(request)
    [sent] = recorder.requests
    assert str(sent.url) == "https://api.anthropic.com/v1/messages"
    assert sent.headers["x-api-key"] == KEY
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert set(sent.headers) == EXPECTED_HEADERS | {"x-api-key", "anthropic-version"}
    assert recorder.body == {
        "model": "claude-haiku-5-5",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hello there"}],
        "system": "sys",
        "temperature": 1.0,
    }
    assert response.provider == "anthropic"
    assert response.model == "claude-haiku-5-5"
    assert (response.text, response.finish_reason) == ("Hello world", "end_turn")
    assert (response.input_tokens, response.output_tokens) == (9, 2)


async def test_anthropic_optional_fields_are_omitted() -> None:
    recorder = Recorder(httpx.Response(200, json=anthropic_body()))
    await anthropic(recorder).complete(make_request())
    assert set(recorder.body) == {"model", "max_tokens", "messages"}


async def test_tenant_input_never_reaches_the_url_or_headers() -> None:
    recorder = Recorder(httpx.Response(200, json=openai_body()))
    hostile = "../../admin?x=1#y"
    await openai(recorder).complete(make_request(model=hostile, system="Host: evil"))
    [sent] = recorder.requests
    assert str(sent.url) == "https://api.openai.com/v1/chat/completions"
    assert set(sent.headers) == EXPECTED_HEADERS | {"authorization"}
    assert hostile not in str(sent.headers)
    assert recorder.body["model"] == hostile


async def test_mock_markers_do_nothing_on_real_providers() -> None:
    recorder = Recorder(httpx.Response(200, json=openai_body()))
    content = "[mock:timeout] [mock:rate_limited]"
    request = make_request(messages=(Message(role="user", content=content),))
    assert (await openai(recorder).complete(request)).text == "Hi!"
    assert recorder.body["messages"][0]["content"] == content


STATUS_ERRORS = [
    (302, ProviderError),
    (400, InvalidRequest),
    (401, ProviderError),
    (403, ProviderError),
    (404, InvalidRequest),
    (408, Timeout),
    (409, ProviderError),
    (413, InvalidRequest),
    (422, InvalidRequest),
    (429, RateLimited),
    (500, ProviderError),
    (502, ProviderError),
    (503, ProviderError),
    (504, Timeout),
    (529, ProviderError),
]


@pytest.mark.parametrize(("status", "error"), STATUS_ERRORS)
@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_status_mapping(status: int, error: type[LLMError], factory: Any) -> None:
    recorder = Recorder(httpx.Response(status, json={"error": {"type": "some_error"}}))
    with pytest.raises(error) as caught:
        await factory(recorder).complete(make_request())
    assert type(caught.value) is error
    assert caught.value.code == "some_error"


async def test_redirects_are_not_followed() -> None:
    response = httpx.Response(302, headers={"location": "https://evil.example/steal"})
    recorder = Recorder(response)
    with pytest.raises(ProviderError):
        await openai(recorder).complete(make_request())
    assert len(recorder.requests) == 1


async def test_anthropic_overloaded_keeps_a_bounded_code() -> None:
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    with pytest.raises(ProviderError) as caught:
        await anthropic(Recorder(httpx.Response(529, json=body))).complete(make_request())
    assert caught.value.code == "overloaded_error"
    assert caught.value.kind == "provider_error"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"error": "flat"}',
        json.dumps({"error": {"code": KEY}}).encode(),
        json.dumps({"error": {"type": "x" * 65}}).encode(),
        json.dumps({"error": {"type": 12}}).encode(),
    ],
)
async def test_unusable_error_codes_are_dropped(body: bytes) -> None:
    with pytest.raises(ProviderError) as caught:
        await openai(Recorder(httpx.Response(500, content=body))).complete(make_request())
    assert caught.value.code is None


@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_overflowing_retry_after_date_is_still_rate_limited(factory: Any) -> None:
    value = "Mon, 01 Jan 2026 00:00:00 +99999999999999999999"
    response = httpx.Response(429, headers={"retry-after": value})
    with pytest.raises(RateLimited) as caught:
        await factory(Recorder(response)).complete(make_request())
    assert caught.value.retry_after_s is None


@pytest.mark.parametrize("status", [429, 500, 529])
@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_deeply_nested_error_body_is_a_provider_error(status: int, factory: Any) -> None:
    body = b'{"error": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"
    with pytest.raises(LLMError) as caught:
        await factory(Recorder(httpx.Response(status, content=body))).complete(make_request())
    assert caught.value.code is None


async def test_rate_limit_carries_retry_after() -> None:
    response = httpx.Response(429, headers={"retry-after": "7"})
    with pytest.raises(RateLimited) as caught:
        await anthropic(Recorder(response)).complete(make_request())
    assert caught.value.retry_after_s == 7.0
    assert caught.value.kind == "rate_limited"
    with pytest.raises(RateLimited) as caught:
        await anthropic(Recorder(httpx.Response(429))).complete(make_request())
    assert caught.value.retry_after_s is None


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("0", 0.0),
        ("7", 7.0),
        (" 12 ", 12.0),
        ("301", 300.0),
        ("9" * 16, 300.0),
        ("9" * 17, None),
        ("-5", None),
        ("1.5", None),
        ("soon", None),
        ("\u0663", None),
        (format_datetime(NOW + timedelta(seconds=120), usegmt=True), 120.0),
        (format_datetime(NOW - timedelta(hours=1), usegmt=True), 0.0),
        (format_datetime(NOW + timedelta(days=2), usegmt=True), 300.0),
        ("Fri, 18 Dec 2026 12:01:00 -0000", 60.0),
        ("Fri, 99 Foo 2026 12:01:00 GMT", None),
        ("Mon, 01 Jan 2026 00:00:00 +99999999999999999999", None),
        ("1 Jan 99999999999999999999 0:0:0 GMT", None),
    ],
)
def test_retry_after_parsing_is_bounded(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value, NOW) == expected


def test_retry_after_date_defaults_to_the_current_time() -> None:
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=100), usegmt=True)
    delay = parse_retry_after(later)
    assert delay is not None
    assert 90 <= delay <= 100


async def test_declared_oversized_body_is_rejected() -> None:
    # Valid JSON padded past the cap, so only the cap can reject it.
    body = json.dumps(openai_body()).encode()
    response = httpx.Response(200, content=body + b" " * (MAX_BODY_BYTES + 1 - len(body)))
    with pytest.raises(ProviderError):
        await openai(Recorder(response)).complete(make_request())


async def test_streamed_oversized_body_is_rejected() -> None:
    body = json.dumps(anthropic_body()).encode()

    async def chunks() -> AsyncIterator[bytes]:
        yield body
        for _ in range(5):
            yield b" " * (1024 * 1024)

    with pytest.raises(ProviderError):
        await anthropic(Recorder(httpx.Response(200, content=chunks()))).complete(make_request())


@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_compressed_responses_are_refused(factory: Any) -> None:
    recorder = Recorder(
        httpx.Response(
            200,
            content=gzip.compress(json.dumps(openai_body()).encode()),
            headers={"content-encoding": "gzip"},
        )
    )
    with pytest.raises(ProviderError):
        await factory(recorder).complete(make_request())
    assert recorder.requests[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    ("status", "error", "headers"),
    [
        (429, RateLimited, {"retry-after": "3"}),
        (504, Timeout, {}),
        (500, ProviderError, {}),
    ],
)
@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_compressed_error_keeps_its_status_kind(
    status: int, error: type[LLMError], headers: dict[str, str], factory: Any
) -> None:
    content = gzip.compress(json.dumps({"error": {"type": "some_error"}}).encode())
    response = httpx.Response(
        status, content=content, headers={"content-encoding": "gzip"} | headers
    )
    with pytest.raises(error) as caught:
        await factory(Recorder(response)).complete(make_request())
    assert type(caught.value) is error
    assert caught.value.code is None
    if isinstance(caught.value, RateLimited):
        assert caught.value.retry_after_s == 3.0


async def test_empty_content_encoding_is_identity() -> None:
    response = httpx.Response(200, json=openai_body(), headers={"content-encoding": ""})
    assert (await openai(Recorder(response)).complete(make_request())).text == "Hi!"


async def test_default_client_ignores_proxies_and_verifies_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    client = new_client()
    assert not client._mounts
    assert client.trust_env is False
    pool = client._transport._pool  # type: ignore[attr-defined]
    assert pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
    await client.aclose()


async def test_body_at_the_cap_is_read() -> None:
    body = json.dumps(openai_body()).encode()
    padded = body + b" " * (MAX_BODY_BYTES - len(body))
    response = await openai(Recorder(httpx.Response(200, content=padded))).complete(make_request())
    assert response.text == "Hi!"


MALFORMED_OPENAI = [
    b"",
    b"not json",
    b"[1, 2]",
    json.dumps(openai_body(choices=[])).encode(),
    json.dumps({k: v for k, v in openai_body().items() if k != "usage"}).encode(),
    json.dumps(openai_body(usage={"prompt_tokens": -1, "completion_tokens": 1})).encode(),
    json.dumps(openai_body(choices=[{"message": {"content": 5}}])).encode(),
    json.dumps(openai_body(model=None)).encode(),
]


@pytest.mark.parametrize("body", MALFORMED_OPENAI)
async def test_malformed_openai_responses(body: bytes) -> None:
    with pytest.raises(ProviderError):
        await openai(Recorder(httpx.Response(200, content=body))).complete(make_request())


@pytest.mark.parametrize(
    "overrides",
    [
        {"usage": {"prompt_tokens": 10**15, "completion_tokens": 1}},
        {"usage": {"prompt_tokens": 1, "completion_tokens": "7"}},
        {"model": "x" * 100_000},
        {"choices": [{"message": {"content": "x"}, "finish_reason": "y" * 2_000_000}]},
        {"choices": [{"message": {"content": "x"}, "finish_reason": "stop\n"}]},
    ],
)
async def test_out_of_range_openai_responses(overrides: dict[str, Any]) -> None:
    content = json.dumps(openai_body(**overrides)).encode()
    with pytest.raises(ProviderError):
        await openai(Recorder(httpx.Response(200, content=content))).complete(make_request())


@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_closed_client_is_a_provider_error(factory: Any) -> None:
    provider = factory(Recorder(httpx.Response(200, json=openai_body())))
    await provider.aclose()
    with pytest.raises(ProviderError):
        await provider.complete(make_request())


MALFORMED_ANTHROPIC = [
    b"{",
    json.dumps(anthropic_body(content="text")).encode(),
    json.dumps(anthropic_body(usage={"input_tokens": 1})).encode(),
    json.dumps({k: v for k, v in anthropic_body().items() if k != "model"}).encode(),
]


@pytest.mark.parametrize("body", MALFORMED_ANTHROPIC)
async def test_malformed_anthropic_responses(body: bytes) -> None:
    with pytest.raises(ProviderError):
        await anthropic(Recorder(httpx.Response(200, content=body))).complete(make_request())


async def test_slow_server_times_out_within_the_deadline() -> None:
    async def stall(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200)

    started = time.monotonic()
    with pytest.raises(Timeout):
        await openai(stall).complete(make_request(timeout_s=1))
    assert time.monotonic() - started < 2


async def test_trickling_body_times_out_within_the_deadline() -> None:
    async def trickle() -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.1)

    started = time.monotonic()
    with pytest.raises(Timeout):
        await anthropic(Recorder(httpx.Response(200, content=trickle()))).complete(
            make_request(timeout_s=1)
        )
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (httpx.ReadTimeout("read timed out"), Timeout),
        (httpx.ConnectTimeout("connect timed out"), Timeout),
        (httpx.ConnectError("refused"), ProviderError),
        (httpx.RemoteProtocolError("bad"), ProviderError),
    ],
)
async def test_transport_failures(exc: Exception, error: type[LLMError]) -> None:
    def fail(_: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(error) as caught:
        await openai(fail).complete(make_request())
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


@pytest.fixture
def log_stream(caplog: pytest.LogCaptureFixture) -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    logging.getLogger().addHandler(caplog.handler)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    yield stream
    configure_logging("INFO")


def _echo_key(status: int) -> httpx.Response:
    message = f"Incorrect API key provided: {KEY}"
    return httpx.Response(status, json={"error": {"message": message, "code": KEY}})


@pytest.mark.parametrize("status", [200, 401, 500])
@pytest.mark.parametrize("factory", [openai, anthropic])
async def test_key_never_leaks(
    status: int, factory: Any, log_stream: io.StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    provider: LLMProvider = factory(Recorder(_echo_key(status)))
    with pytest.raises(ProviderError) as caught:
        await provider.complete(make_request())
    structlog.get_logger("test").exception("llm_call_failed", exc_info=caught.value)
    exc = caught.value
    rendered = [
        str(exc),
        repr(exc),
        repr(exc.args),
        str(exc.code),
        "".join(traceback.format_exception(exc)),
        repr(provider),
        str(provider),
        repr(vars(provider)),
        caplog.text,
        log_stream.getvalue(),
    ]
    assert "HTTP Request" in caplog.text
    assert "llm_call_failed" in log_stream.getvalue()
    for text in rendered:
        assert KEY not in text
        assert "Incorrect API key" not in text
