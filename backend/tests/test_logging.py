import io
import json
import logging
from collections.abc import Iterator

import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from agentops_server.core.config import Settings
from agentops_server.core.logging import configure_logging
from agentops_server.main import create_app
from tests.conftest import DUMMY_URL

FAKE_KEY = "sk-ant-api03-" + "A1b2C3d4E5" * 4


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    yield stream
    configure_logging("INFO")


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


def test_structlog_events_are_json_and_redacted(log_stream: io.StringIO) -> None:
    structlog.get_logger("test").info("login", password="hunter2hunter2", note=f"key {FAKE_KEY}")
    [line] = _lines(log_stream)
    assert line["event"] == "login"
    assert line["level"] == "info"
    assert line["password"] == "[REDACTED:password]"
    assert FAKE_KEY not in json.dumps(line)


def test_stdlib_loggers_are_redacted(log_stream: io.StringIO) -> None:
    logging.getLogger("sqlalchemy.engine").warning("connect failed for %s", f"Bearer {FAKE_KEY}")
    [line] = _lines(log_stream)
    assert line["logger"] == "sqlalchemy.engine"
    assert FAKE_KEY not in log_stream.getvalue()


def test_exception_text_is_redacted(log_stream: io.StringIO) -> None:
    try:
        raise RuntimeError(f"provider rejected {FAKE_KEY}")
    except RuntimeError:
        structlog.get_logger("test").exception("call_failed")
    assert "RuntimeError" in log_stream.getvalue()
    assert FAKE_KEY not in log_stream.getvalue()


def test_uvicorn_access_log_is_disabled(log_stream: io.StringIO) -> None:
    logging.getLogger("uvicorn.access").info("GET /x?token=%s 200", FAKE_KEY)
    assert log_stream.getvalue() == ""


async def test_access_log_omits_query_string() -> None:
    app = create_app(Settings(database_url=DUMMY_URL, database_auth_url=DUMMY_URL))
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/healthz?api_key=plain-secret-value")
    finally:
        configure_logging("INFO")
    [line] = [entry for entry in _lines(stream) if entry["event"] == "http_request"]
    assert line["path"] == "/api/v1/healthz"
    assert line["status"] == 200
    assert line["request_id"] == response.headers["x-request-id"]
    assert "plain-secret-value" not in stream.getvalue()


def test_httpx_info_logs_are_silenced(log_stream: io.StringIO) -> None:
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/v1?key=abc")
    assert log_stream.getvalue() == ""
