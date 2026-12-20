"""The AgentOps client: validated configuration, the item sink and trace creation."""

import logging
import math
import os
import re
import threading
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from agentops.queue import Item, Sink
from agentops.trace import Trace, valid_name

log = logging.getLogger("agentops")

_API_KEY = re.compile(r"aok_[a-z0-9]{8}_[0-9a-f]{64}")
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
# urlsplit drops tab, CR and LF silently, so the guard would check another URL than httpx gets.
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
MAX_BATCH_ITEMS = 500
# The server refuses bodies over 1 MiB; the rest leaves room for the JSON envelope.
MAX_BATCH_BYTES = 1_000_000
MIN_BATCH_BYTES = 1024


def _int(name: str, value: object, low: int, high: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if value < low or (high is not None and value > high):
        bound = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ValueError(f"{name} must be {bound}")
    return value


def _seconds(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number of seconds")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number above 0")
    return float(value)


def _endpoint_problem(  # noqa: PLR0911
    endpoint: object, allow_insecure: bool
) -> tuple[int, str] | None:
    """The log level and message that disable the client, or None when the endpoint is usable."""
    if not isinstance(endpoint, str):
        return logging.ERROR, "agentops: endpoint must be a string; the client is disabled"
    if _CONTROL.search(endpoint):
        return logging.ERROR, "agentops: endpoint must not contain spaces or control characters"
    try:
        parts = urlsplit(endpoint)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return logging.ERROR, "agentops: endpoint is not a valid URL; the client is disabled"
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return logging.ERROR, "agentops: endpoint must be an http or https URL with a host"
    if "@" in parts.netloc:
        return logging.ERROR, "agentops: endpoint must not contain credentials"
    if parts.query or parts.fragment:
        return logging.ERROR, "agentops: endpoint must not contain a query or fragment"
    if scheme == "http" and parts.hostname.lower() not in _LOOPBACK:
        if not allow_insecure:
            return logging.ERROR, (
                "agentops: plain http is refused for a non loopback host; use https or set "
                "allow_insecure=True; the client is disabled"
            )
        log.warning("agentops: sending over plain http to a non loopback host (allow_insecure)")
    return None


class AgentOps:
    """Records executions and spans as ingest items; never raises into user code after init."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        endpoint: str = "http://localhost:8000",
        verify: bool | str = True,
        batch_size: int = 100,
        max_batch_bytes: int = 900_000,
        flush_interval: float = 2.0,
        max_queue_size: int = 10_000,
        request_timeout: float = 5.0,
        max_retries: int = 5,
        redact: bool = True,
        enabled: bool = True,
        allow_insecure: bool = False,
    ) -> None:
        self.batch_size = _int("batch_size", batch_size, 1, MAX_BATCH_ITEMS)
        self.max_batch_bytes = _int(
            "max_batch_bytes", max_batch_bytes, MIN_BATCH_BYTES, MAX_BATCH_BYTES
        )
        self.flush_interval = _seconds("flush_interval", flush_interval)
        self.max_queue_size = _int("max_queue_size", max_queue_size, 1)
        self.request_timeout = _seconds("request_timeout", request_timeout)
        self.max_retries = _int("max_retries", max_retries, 0, 10)
        if not isinstance(verify, (bool, str)):
            raise ValueError("verify must be a bool or a path to a CA bundle")
        self.verify = verify
        self.redact = bool(redact)
        # Set only once validated: a refused endpoint may hold credentials.
        self.endpoint = ""
        self._lock = threading.Lock()
        self._warned: set[str] = set()
        self._sink = Sink(self.max_queue_size)
        self._api_key = ""
        self.enabled = bool(enabled) and self._configure(api_key, endpoint, allow_insecure)

    def _configure(self, api_key: str | None, endpoint: object, allow_insecure: bool) -> bool:
        key = api_key if api_key is not None else os.environ.get("AGENTOPS_API_KEY")
        if not isinstance(key, str) or not _API_KEY.fullmatch(key):
            log.warning(
                "agentops: api_key is missing or malformed (expected aok_<prefix>_<secret>); "
                "the client is disabled"
            )
            return False
        problem = _endpoint_problem(endpoint, bool(allow_insecure))
        if problem:
            log.log(*problem)
            return False
        self._api_key = key
        self.endpoint = cast("str", endpoint).rstrip("/")
        return True

    def __repr__(self) -> str:
        return f"AgentOps(endpoint={self.endpoint!r}, enabled={self.enabled})"

    def warn_once(self, key: str, message: str) -> None:
        with self._lock:
            if key in self._warned:
                return
            self._warned.add(key)
        log.warning(message)

    def enqueue(self, item: Item) -> None:
        if self.enabled and not self._sink.put(item):
            self.warn_once("queue_full", "agentops: the queue is full; new items are dropped")

    def trace(
        self,
        agent_name: str | None = None,
        name: str | None = None,
        input: Any = None,
        metadata: dict[str, Any] | None = None,
        agent_id: str | UUID | None = None,
    ) -> Trace:
        """A trace to use with "with" or "async with"; a dummy when disabled or misused."""
        if not self.enabled:
            return Trace(self, live=False)
        if (agent_name is None) == (agent_id is None):
            self.warn_once(
                "trace_agent", "agentops: trace() needs exactly one of agent_name and agent_id"
            )
            return Trace(self, live=False)
        if agent_name is not None and not valid_name(agent_name):
            self.warn_once(
                "agent_name", "agentops: agent_name must be a printable string of 1 to 100 chars"
            )
            return Trace(self, live=False)
        if agent_id is not None:
            try:
                agent_id = UUID(str(agent_id))
            except ValueError:
                self.warn_once("agent_id", "agentops: agent_id must be a UUID")
                return Trace(self, live=False)
        try:
            return Trace(
                self,
                live=True,
                agent_name=agent_name,
                agent_id=None if agent_id is None else str(agent_id),
                name=name,
                input=input,
                metadata=metadata,
            )
        except Exception as exc:
            self.warn_once(f"trace:{type(exc).__name__}", "agentops: trace() failed internally")
            return Trace(self, live=False)

    def flush(self, timeout: float | None = None) -> None:
        """Send everything queued. No op until the transport lands (Phase 4 step 2)."""

    def shutdown(self) -> None:
        """Flush and stop the transport. No op until the transport lands (Phase 4 step 2)."""

    def stats(self) -> dict[str, int]:
        return {"sent": 0, "dropped": self._sink.dropped, "rejected": 0, "retried": 0}

    def _drain(self) -> list[Item]:
        """Every queued item, oldest first; for tests until the transport consumes the queue."""
        return self._sink.drain()
