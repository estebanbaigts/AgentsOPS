"""The AgentOps client: validated configuration, the item sink and trace creation."""

import atexit
import contextlib
import logging
import math
import os
import queue
import re
import threading
import time
import weakref
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from agentops.trace import Trace, valid_name
from agentops.transport import Item, Transport, proxy_for

log = logging.getLogger("agentops")

_API_KEY = re.compile(r"aok_[a-z0-9]{8}_[0-9a-f]{64}")
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
# urlsplit drops tab, CR and LF silently, so the guard would check another URL than httpx gets.
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
_EXIT_TIMEOUT = 2.0
# Weak, so registering never keeps a client alive.
_clients: "weakref.WeakSet[AgentOps]" = weakref.WeakSet()
_clients_lock = threading.Lock()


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
    # A bare "?" or "#" passes urlsplit but would swallow the /api/v1/ingest path appended to it.
    if "?" in endpoint or "#" in endpoint:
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
        flush_interval: float = 2.0,
        max_queue_size: int = 10_000,
        request_timeout: float = 5.0,
        max_retries: int = 5,
        redact: bool = True,
        enabled: bool = True,
        allow_insecure: bool = False,
        _transport: httpx.BaseTransport | None = None,
    ) -> None:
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
        self._api_key = ""
        self._http_transport = _transport
        self._proxy: str | None = None
        self._transport: Transport | None = None
        self._finalizer: weakref.finalize[[], AgentOps] | None = None
        self.enabled = bool(enabled) and self._configure(api_key, endpoint, allow_insecure)
        if self.enabled:
            self._reset()
            with _clients_lock:
                _clients.add(self)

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
        self._proxy = proxy_for(self.endpoint)
        return True

    def _reset(self) -> None:
        """A fresh transport: at start, and in a forked child that must not reuse the parent's."""
        from agentops import __version__  # noqa: PLC0415

        self._lock = threading.Lock()
        self._pid = os.getpid()
        if self._finalizer is not None:  # in a fork child the old queue lock may be held forever
            self._finalizer.detach()
        # A shut down client, or one whose key was refused, stays stopped in a forked child.
        stopped = self._transport is not None and self._transport.stopped
        self._transport = Transport(
            url=f"{self.endpoint}/api/v1/ingest",
            api_key=self._api_key,
            user_agent=f"agentops-python/{__version__}",
            verify=self.verify,
            request_timeout=self.request_timeout,
            flush_interval=self.flush_interval,
            max_queue_size=self.max_queue_size,
            max_retries=self.max_retries,
            proxy=self._proxy,
            transport=self._http_transport,
        )
        if stopped:
            self._transport.shutdown(0)
        # The thread never holds the client, so a client dropped unshut is collected and stops it.
        self._finalizer = weakref.finalize(self, self._transport.close)
        self._finalizer.atexit = False

    def __repr__(self) -> str:
        return f"AgentOps(endpoint={self.endpoint!r}, enabled={self.enabled})"

    def warn_once(self, key: str, message: str) -> None:
        with self._lock:
            if key in self._warned:
                return
            self._warned.add(key)
        log.warning(message)

    def enqueue(self, item: Item) -> None:
        if self._transport is None:
            return
        if self._pid != os.getpid():  # fallback when the fork hook did not run
            self._reset()
        if not self._transport.put(item):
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

    def flush(self, timeout: float | None = None) -> bool:
        """Wait until every item queued before the call is sent or dropped; False on timeout."""
        return True if self._transport is None else self._transport.flush(timeout)

    def shutdown(self, timeout: float | None = 5.0) -> None:
        """Flush, then stop sending; later items are dropped and counted. Idempotent."""
        if self._transport is not None:
            self._transport.shutdown(timeout)

    def stats(self) -> dict[str, int]:
        empty = {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}
        return empty if self._transport is None else self._transport.stats()


def _shutdown_all() -> None:
    deadline = time.monotonic() + _EXIT_TIMEOUT
    clients = [c for c in list(_clients) if c._transport is not None]
    # Every client flushes at once, so one slow endpoint cannot use up the budget of the others.
    markers = []
    for client in clients:
        with contextlib.suppress(queue.Full):
            markers.append(cast("Transport", client._transport).mark(0))
    for marker in markers:
        if marker is not None:
            marker.wait(max(0.0, deadline - time.monotonic()))
    for client in clients:
        client.shutdown(max(0.0, deadline - time.monotonic()))


def _after_fork_in_child() -> None:
    global _clients_lock  # noqa: PLW0603
    _clients_lock = threading.Lock()
    for client in list(_clients):
        client._reset()


atexit.register(_shutdown_all)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
