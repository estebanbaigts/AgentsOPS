from typing import Any

import pytest
from pydantic import SecretStr

from agentops_server.main import create_app
from agentops_server.modules.llm.errors import ProviderNotAllowed, ProviderNotConfigured
from agentops_server.modules.llm.mock import MockProvider
from agentops_server.modules.llm.providers import (
    AnthropicProvider,
    HTTPProvider,
    OpenAICompatibleProvider,
)
from agentops_server.modules.llm.registry import build_registry, close_registry, resolve
from tests.conftest import offline_settings
from tests.llm.conftest import KEY

KEYS: dict[str, Any] = {
    "openai_compat_api_key": SecretStr(KEY),
    "anthropic_api_key": SecretStr(KEY),
}
ALL = {"mock", "openai", "anthropic"}


async def test_only_mock_without_keys() -> None:
    registry = build_registry(offline_settings())
    assert list(registry) == ["mock"]
    assert isinstance(registry["mock"], MockProvider)


async def test_configured_providers_are_listed_by_system() -> None:
    registry = build_registry(offline_settings(**KEYS))
    assert set(registry) == ALL
    assert isinstance(registry["openai"], OpenAICompatibleProvider)
    assert isinstance(registry["anthropic"], AnthropicProvider)
    assert KEY not in repr(registry)
    await close_registry(registry)
    custom = build_registry(offline_settings(**KEYS, openai_compat_system="groq"))
    assert set(custom) == {"mock", "groq", "anthropic"}
    assert custom["groq"].name == "groq"
    await close_registry(custom)


async def test_resolve_allowed_and_configured() -> None:
    registry = build_registry(offline_settings(**KEYS))
    for name in ALL:
        assert resolve(registry, ALL, name) is registry[name]
    assert resolve(registry, ["mock"], "mock") is registry["mock"]
    await close_registry(registry)


@pytest.mark.parametrize("name", ["openai", "anthropic"])
def test_allowed_but_not_configured(name: str) -> None:
    with pytest.raises(ProviderNotConfigured) as caught:
        resolve(build_registry(offline_settings()), ALL, name)
    assert caught.value.code == "provider_not_configured"
    assert caught.value.status == 422


@pytest.mark.parametrize(
    ("allowed", "name"),
    [({"mock"}, "openai"), ({"mock"}, "anthropic"), (set(), "mock"), (ALL, "azure"), (ALL, "")],
)
async def test_not_allowed_even_when_configured(allowed: set[str], name: str) -> None:
    registry = build_registry(offline_settings(**KEYS))
    with pytest.raises(ProviderNotAllowed) as caught:
        resolve(registry, allowed, name)
    assert caught.value.code == "provider_not_allowed"
    await close_registry(registry)


async def test_openai_allowlist_entry_maps_to_a_custom_system() -> None:
    registry = build_registry(offline_settings(**KEYS, openai_compat_system="groq"))
    groq = registry["groq"]
    assert resolve(registry, {"openai"}, "groq") is groq
    assert resolve(registry, {"openai"}, "openai") is groq
    for name in ("groq", "openai"):
        with pytest.raises(ProviderNotAllowed):
            resolve(registry, {"mock", "anthropic"}, name)
    with pytest.raises(ProviderNotAllowed):
        resolve(registry, ALL - {"openai"} | {"groq"}, "groq")
    await close_registry(registry)


async def test_clients_are_closed_at_shutdown() -> None:
    app = create_app(offline_settings(**KEYS))
    for _ in range(2):
        async with app.router.lifespan_context(app):
            registry = app.state.llm_providers
            clients = [p._client for p in registry.values() if isinstance(p, HTTPProvider)]
            assert len(clients) == 2
            assert not any(client.is_closed for client in clients)
        assert all(client.is_closed for client in clients)
