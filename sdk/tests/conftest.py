"""A configured client and helpers to read the items it sent."""

import json
import threading
import weakref
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from agentops import AgentOps
from agentops.client import _shutdown_all

# Built by concatenation so secret scanners never see a whole key in the source.
KEY = "aok_" + "abcd1234" + "_" + "0123456789abcdef" * 4


@pytest.fixture(autouse=True)
def _no_env_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AGENTOPS_API_KEY", raising=False)
    yield
    _shutdown_all()
    for thread in threading.enumerate():  # a collected client stops its thread asynchronously
        if thread.name == "agentops-transport":
            thread.join(10)


def senders() -> int:
    return sum(t.name == "agentops-transport" for t in threading.enumerate())


class Recorder:
    """A server that accepts every item and keeps the request bodies."""

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.read = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        items = json.loads(request.content)["items"]
        self.batches.append(items)
        return httpx.Response(200, json={"accepted": len(items), "rejected": []})


_recorders: "weakref.WeakKeyDictionary[AgentOps, Recorder]" = weakref.WeakKeyDictionary()


def make(**options: Any) -> AgentOps:
    """A client that sends to a Recorder; read what it sent with drain()."""
    recorder = Recorder()
    client = AgentOps(**{"api_key": KEY, **options}, _transport=httpx.MockTransport(recorder))
    _recorders[client] = recorder
    return client


@pytest.fixture
def client() -> AgentOps:
    return make()


def drain(client: AgentOps) -> list[dict[str, Any]]:
    """Flushes, then returns the items sent since the last call, without repeated executions."""
    assert client.flush(timeout=10)
    recorder = _recorders.get(client)
    if recorder is None:
        return []
    seen = {i["trace_id"] for b in recorder.batches[: recorder.read] for i in b}
    items = []
    for batch in recorder.batches[recorder.read :]:
        for item in batch:
            if item["type"] != "execution" or item["trace_id"] not in seen:
                items.append(item)
            seen.add(item["trace_id"])
    recorder.read = len(recorder.batches)
    return items


def spans(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [i for i in items if i["type"] == "span"]


def by_name(items: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [i for i in spans(items) if i["name"] == name]
