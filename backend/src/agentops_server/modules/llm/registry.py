"""The server's configured providers and the per tenant resolution."""

from collections.abc import Collection
from typing import Final

import httpx

from agentops_server.core.config import Settings
from agentops_server.modules.llm.errors import ProviderNotAllowed, ProviderNotConfigured
from agentops_server.modules.llm.mock import MockProvider
from agentops_server.modules.llm.providers import (
    AnthropicProvider,
    HTTPProvider,
    OpenAICompatibleProvider,
)
from agentops_server.modules.llm.types import LLMProvider

type Registry = dict[str, LLMProvider]

# The tenant allowlist names the OpenAI compatible provider this way, whatever its system.
OPENAI_ALLOWLIST_NAME: Final = "openai"


def build_registry(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> Registry:
    registry: Registry = {"mock": MockProvider(settings.llm_mock_seed)}
    if settings.openai_compat_api_key is not None:
        registry[settings.openai_compat_system] = OpenAICompatibleProvider(
            settings.openai_compat_system,
            settings.openai_compat_base_url,
            settings.openai_compat_api_key,
            transport,
        )
    if settings.anthropic_api_key is not None:
        registry["anthropic"] = AnthropicProvider(
            settings.anthropic_base_url, settings.anthropic_api_key, transport
        )
    return registry


async def close_registry(registry: Registry) -> None:
    for provider in registry.values():
        if isinstance(provider, HTTPProvider):
            await provider.aclose()


def resolve(
    registry: Registry, tenant_allowed_providers: Collection[str], name: str
) -> LLMProvider:
    """The allowlist is checked first, so a tenant cannot probe the server's keys."""
    provider = registry.get(name)
    openai = name == OPENAI_ALLOWLIST_NAME or isinstance(provider, OpenAICompatibleProvider)
    if (OPENAI_ALLOWLIST_NAME if openai else name) not in tenant_allowed_providers:
        raise ProviderNotAllowed
    if provider is None and openai:
        compatible = (p for p in registry.values() if isinstance(p, OpenAICompatibleProvider))
        provider = next(compatible, None)
    if provider is None:
        raise ProviderNotConfigured
    return provider
