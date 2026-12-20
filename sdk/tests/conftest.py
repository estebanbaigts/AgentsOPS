"""A configured client and helpers to read the items it queued."""

from typing import Any

import pytest

from agentops import AgentOps

# Built by concatenation so secret scanners never see a whole key in the source.
KEY = "aok_" + "abcd1234" + "_" + "0123456789abcdef" * 4


@pytest.fixture(autouse=True)
def _no_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTOPS_API_KEY", raising=False)


@pytest.fixture
def client() -> AgentOps:
    return AgentOps(api_key=KEY)


def drain(client: AgentOps) -> list[dict[str, Any]]:
    return client._drain()


def spans(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [i for i in items if i["type"] == "span"]


def by_name(items: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [i for i in spans(items) if i["name"] == name]
