import pytest
from pydantic import SecretStr, ValidationError

from agentops_server.core.config import Environment
from tests.conftest import offline_settings
from tests.llm.conftest import KEY

FIELDS = ["openai_compat_base_url", "anthropic_base_url"]


def test_defaults() -> None:
    settings = offline_settings()
    assert settings.openai_compat_base_url == "https://api.openai.com/v1"
    assert settings.anthropic_base_url == "https://api.anthropic.com"
    assert settings.openai_compat_system == "openai"
    assert settings.openai_compat_api_key is None
    assert settings.anthropic_api_key is None
    assert settings.llm_mock_seed == 42


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize(
    "url",
    [
        "https://llm.internal:8443/v1",
        "https://api.example.com/",
        "http://localhost:11434/v1",
        "http://127.0.0.1:8080",
        "http://[::1]:8000/v1",
        "https://" + "bücher.example".encode("idna").decode() + "/v1",
    ],
)
def test_accepted_base_urls(field: str, url: str) -> None:
    assert getattr(offline_settings(**{field: url}), field) == url


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/SECRETVALUE",
        "http://localhost.example.com/SECRETVALUE",
        "https://user:SECRETVALUE@api.example.com",
        "https://SECRETVALUE@api.example.com",
        "https://api.example.com/v1?key=SECRETVALUE",
        "https://api.example.com/v1?",
        "https://api.example.com/v1#SECRETVALUE",
        "ftp://api.example.com/SECRETVALUE",
        "api.example.com/SECRETVALUE",
        "/v1/SECRETVALUE",
        "https:///SECRETVALUE",
        "https://api.example.com:99999/SECRETVALUE",
        "https://api.example.com/SECRETVALUE path",
        "https://api.example.com/SECRETVALUE\u00e9",
        "",
    ],
)
def test_rejected_base_urls_are_not_echoed(field: str, url: str) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(**{field: url})
    assert "SECRETVALUE" not in str(caught.value)
    assert field in str(caught.value)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("url", ["http://localhost:11434", "http://127.0.0.1", "http://[::1]"])
def test_local_http_is_refused_in_production(field: str, url: str) -> None:
    with pytest.raises(ValidationError):
        offline_settings(**{field: url, "environment": Environment.PRODUCTION})
    offline_settings(**{field: "https://api.example.com", "environment": Environment.PRODUCTION})


@pytest.mark.parametrize("system", ["", "Open AI", "-openai", "mock", "anthropic", "a" * 65])
def test_invalid_openai_compat_system(system: str) -> None:
    with pytest.raises(ValidationError):
        offline_settings(openai_compat_system=system)


def test_keys_are_read_from_the_environment_and_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOPS_OPENAI_COMPAT_API_KEY", KEY)
    monkeypatch.setenv("AGENTOPS_ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("AGENTOPS_OPENAI_COMPAT_SYSTEM", "groq")
    monkeypatch.setenv("AGENTOPS_LLM_MOCK_SEED", "7")
    settings = offline_settings()
    assert isinstance(settings.openai_compat_api_key, SecretStr)
    assert settings.openai_compat_api_key.get_secret_value() == KEY
    assert (settings.openai_compat_system, settings.llm_mock_seed) == ("groq", 7)
    assert KEY not in repr(settings)
    assert KEY not in str(settings)
    assert KEY not in str(settings.model_dump())


def test_invalid_url_from_environment_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOPS_ANTHROPIC_BASE_URL", "https://u:SECRETVALUE@x.example")
    with pytest.raises(ValidationError) as caught:
        offline_settings()
    assert "SECRETVALUE" not in str(caught.value)


@pytest.mark.parametrize("field", ["openai_compat_api_key", "anthropic_api_key"])
@pytest.mark.parametrize(
    "key",
    ["SECRETVALUE\n", " SECRETVALUE", "SECRETVALUE\r\nX-Evil: 1", "SECRET\u2019VALUE", ""],
)
def test_malformed_api_keys_are_rejected_without_echo(field: str, key: str) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(**{field: SecretStr(key)})
    assert "SECRET" not in str(caught.value)
    assert field in str(caught.value)


@pytest.mark.parametrize("field", FIELDS)
def test_base_urls_httpx_cannot_parse_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError) as caught:
        offline_settings(**{field: "https://[v1.x]/", "environment": Environment.PRODUCTION})
    assert "v1.x" not in str(caught.value)
