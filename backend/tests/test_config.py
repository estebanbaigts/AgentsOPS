import base64
import json
from collections.abc import Callable

import pytest
from pydantic import SecretStr, ValidationError

from agentops_server.core.config import Settings
from tests.conftest import offline_settings

SHORT = "too-short-secret-value"


def test_valid_settings_build() -> None:
    settings = offline_settings()
    assert max(settings.api_key_peppers) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"jwt_secret": SecretStr(SHORT)},
        {"api_key_peppers": {1: SecretStr(SHORT)}},
        {"api_key_peppers": {1: SecretStr("p" * 32), 2: SecretStr(SHORT)}},
        {"api_key_peppers": {}},
        {"api_key_peppers": {0: SecretStr("p" * 32)}},
    ],
)
def test_weak_secrets_are_rejected_without_echoing_them(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(**overrides)
    assert SHORT not in str(caught.value)


def test_secrets_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    peppers = {"1": "a" * 32, "2": "b" * 32}
    monkeypatch.setenv("AGENTOPS_DATABASE_URL", "postgresql+asyncpg://x@h/d")
    monkeypatch.setenv("AGENTOPS_DATABASE_AUTH_URL", "postgresql+asyncpg://x@h/d")
    monkeypatch.setenv("AGENTOPS_REDIS_URL", "redis://h:6379/0")
    monkeypatch.setenv("AGENTOPS_JWT_SECRET", "j" * 32)
    monkeypatch.setenv("AGENTOPS_API_KEY_PEPPERS", json.dumps(peppers))
    monkeypatch.setenv("AGENTOPS_MASTER_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("AGENTOPS_MASTER_KEY_ID", "mk-1")
    settings = Settings()
    assert settings.master_key_bytes() == b"k" * 32
    assert settings.master_key_id == "mk-1"
    assert {v: p.get_secret_value() for v, p in settings.api_key_peppers.items()} == {
        1: "a" * 32,
        2: "b" * 32,
    }
    assert "b" * 32 not in repr(settings)


def test_short_secret_from_environment_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOPS_JWT_SECRET", SHORT)
    with pytest.raises(ValidationError) as caught:
        Settings()
    assert SHORT not in str(caught.value)


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
def test_master_key_accepts_both_base64_alphabets(encode: Callable[[bytes], bytes]) -> None:
    # These bytes encode to the characters that differ between the two alphabets.
    raw = b"\xfb\xff" * 16
    value = encode(raw).decode()
    assert offline_settings(master_key=SecretStr(value)).master_key_bytes() == raw
    unpadded = value.rstrip("=")
    assert offline_settings(master_key=SecretStr(unpadded)).master_key_bytes() == raw


@pytest.mark.parametrize(
    "key",
    [
        base64.b64encode(b"k" * 31).decode(),
        base64.b64encode(b"k" * 33).decode(),
        "not*base64*" * 4,
        "",
    ],
)
def test_bad_master_key_is_rejected_without_echoing_it(key: str) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(master_key=SecretStr(key))
    assert "master_key" in str(caught.value)
    if key:
        assert key not in str(caught.value)


@pytest.mark.parametrize("key_id", ["", "x" * 65, "bad\nid"])
def test_bad_master_key_id_is_rejected(key_id: str) -> None:
    with pytest.raises(ValidationError):
        offline_settings(master_key_id=key_id)
