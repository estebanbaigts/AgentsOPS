"""Sends queued items to POST /api/v1/ingest from one daemon thread per client.

Batches leave in queue order, so a batch under retry blocks the ones behind it. This head of line
blocking is accepted: it keeps the items of a trace in order.
"""

import contextlib
import json
import logging
import queue
import random
import re
import ssl
import threading
import time
import urllib.request
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("agentops")

Item = dict[str, Any]
Entry = tuple[Item, bytes]
MAX_BATCH_ITEMS = 100
MAX_BATCH_BYTES = 900_000
# shortcut: past 10_000 traces or 64 MiB of execution items open at once, the oldest lose the
# repeated execution item and rely on it being stored already; raise the bounds if agents need it.
MAX_TRACES = 10_000
MAX_TRACE_BYTES = 64 * 1024 * 1024
BACKOFF_BASE = 0.5
BACKOFF_CAP = 30.0
RETRY_AFTER_CAP = 60
MAX_RESPONSE_BYTES = 65_536
_HEAD, _TAIL = b'{"items":[', b"]}"
_SECONDS = re.compile(r"[0-9]{1,6}")
# Asks the thread to send what is queued before it, then stop.
_STOP = threading.Event()


def encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def retry_delay(retry_after: str | None, retry: int) -> float:
    """Retry-After in seconds when valid (capped), else exponential backoff with full jitter."""
    if retry_after is not None and _SECONDS.fullmatch(retry_after.strip()):
        return float(min(int(retry_after), RETRY_AFTER_CAP))
    return random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * 2**retry))  # noqa: S311


def proxy_for(url: str) -> str | None:
    """The proxy for this endpoint, read once where the client is built, never in a fork child."""
    parts = urlsplit(url)
    if parts.scheme != "https":  # a proxy would read the key of a plain http request
        return None
    proxies = urllib.request.getproxies()
    proxy = proxies.get("https") or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass(parts.hostname or ""):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


def assemble(entries: list[Entry], execs: dict[Any, bytes]) -> list[tuple[bytes, bool]]:
    """The request items, each flagged user or repeat: a trace's execution item goes first."""
    parts: list[tuple[bytes, bool]] = []
    seen: set[Any] = set()
    for item, data in entries:
        trace_id = item.get("trace_id")
        if trace_id not in seen:
            seen.add(trace_id)
            if item.get("type") != "execution" and trace_id in execs:
                parts.append((execs[trace_id], False))
        parts.append((data, True))
    return parts


class Transport:
    def __init__(
        self,
        *,
        url: str,
        api_key: str,
        user_agent: str,
        verify: bool | str,
        request_timeout: float,
        flush_interval: float,
        max_queue_size: int,
        max_retries: int,
        proxy: str | None,
        transport: httpx.BaseTransport | None,
    ) -> None:
        self._url = url
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": user_agent,
            # A compressed reply could expand far past the read cap.
            "Accept-Encoding": "identity",
        }
        self._verify = verify
        self._timeout = request_timeout
        self._interval = flush_interval
        self._max_retries = max_retries
        self._proxy = proxy
        self._transport = transport
        self._queue: queue.Queue[Item | threading.Event] = queue.Queue(max_queue_size)
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._warned: set[str] = set()
        self._stats = {"sent": 0, "dropped": 0, "rejected": 0, "retried": 0}
        self._thread: threading.Thread | None = None
        self._halt = threading.Event()
        self._done = threading.Event()
        self._http: httpx.Client | None = None
        self._execs: OrderedDict[Any, bytes] = OrderedDict()
        self._exec_bytes = 0
        self._pending: list[Entry] = []
        self._present: set[Any] = set()
        self._no_repeat: set[Any] = set()
        self._size = len(_HEAD) + len(_TAIL)
        self._count = 0
        self._oldest = 0.0

    def __repr__(self) -> str:
        return "Transport()"

    def count(self, key: str, n: int = 1) -> None:
        if n:
            with self._lock:
                self._stats[key] += n

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    @property
    def stopped(self) -> bool:
        return self._halt.is_set()

    def _warn_once(self, key: str, message: str) -> None:
        with self._lock:
            if key in self._warned:
                return
            self._warned.add(key)
        log.warning(message)

    def put(self, item: Item) -> bool:
        """Never blocks; False only when the queue is full (the item is dropped and counted)."""
        if self._halt.is_set():
            self.count("dropped")
            return True
        if self._thread is None and not self._start():
            self.count("dropped")
            return True
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.count("dropped")
            return False
        if self._done.is_set():  # the thread stopped and may have drained the queue already
            self._drain()
        return True

    def _start(self) -> bool:
        with self._start_lock:
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="agentops-transport", daemon=True)
                try:
                    thread.start()
                except RuntimeError as exc:  # a thread limit, or interpreter exit
                    self._warn_once(
                        "start",
                        f"agentops: the sender thread could not start ({_kind(exc)}); the item "
                        "was dropped",
                    )
                    return False
                self._thread = thread
        return True

    def mark(self, timeout: float | None) -> threading.Event | None:
        """A marker set once everything queued before it is sent or dropped; None if no thread."""
        if self._thread is None or self._done.is_set():
            return None
        marker = threading.Event()
        self._queue.put(marker, timeout=timeout)
        return marker

    def flush(self, timeout: float | None) -> bool:
        try:
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            marker = self.mark(_left(deadline))
            # A thread that stopped meanwhile drains the queue, marker included.
            return marker is None or self._done.is_set() or marker.wait(_left(deadline))
        except Exception:
            return False

    def close(self) -> None:
        """Never blocks: the thread sends what is queued, then stops (a client collected unshut)."""
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            self._halt.set()

    def shutdown(self, timeout: float | None) -> None:
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        self.flush(timeout)
        self._halt.set()
        thread = self._thread
        if thread is None:
            return
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(threading.Event())  # wakes a thread blocked on an empty queue
        left = _left(deadline)
        # Halt wakes a backoff or an idle wait at once, so a short join counts its batch.
        thread.join(None if left is None else max(left, 0.1))

    def _run(self) -> None:
        try:
            self._http = self._client()
            while not self._halt.is_set():
                self._step()
        except Exception as exc:
            log.warning(
                "agentops: the sender could not start (%s); sending is disabled", _kind(exc)
            )
            self._halt.set()
        finally:
            self._finish()

    def _client(self) -> httpx.Client:
        verify = (
            self._verify
            if isinstance(self._verify, bool)
            else ssl.create_default_context(cafile=self._verify)
        )
        # A transport of our own, so httpx never looks up proxies (that crashes a forked child).
        transport = self._transport or httpx.HTTPTransport(verify=verify, proxy=self._proxy)
        return httpx.Client(
            headers=self._headers,
            timeout=self._timeout,
            follow_redirects=False,
            transport=transport,
        )

    def _step(self) -> None:
        try:
            timeout = None
            if self._pending:
                timeout = max(0.0, self._oldest + self._interval - time.monotonic())
            try:
                entry = self._queue.get(timeout=timeout)
            except queue.Empty:
                self._send_pending()
                return
            if isinstance(entry, threading.Event):
                try:
                    self._send_pending()
                finally:
                    entry.set()
                    if entry is _STOP:
                        self._halt.set()
                return
            self._add(entry)
        except Exception as exc:
            self._unexpected(exc)

    def _unexpected(self, exc: Exception) -> None:
        self._warn_once(
            f"sender:{_kind(exc)}",
            f"agentops: the sender hit an unexpected {_kind(exc)}; it continues",
        )

    def _add(self, item: Item) -> None:
        try:
            data = encode(item)
        except (TypeError, ValueError) as exc:
            self.count("dropped")
            self._warn_once("encode", f"agentops: an item could not be encoded ({_kind(exc)})")
            return
        if len(_HEAD) + len(data) + len(_TAIL) > MAX_BATCH_BYTES:
            self.count("dropped")
            log.warning("agentops: an item over %d bytes was dropped", MAX_BATCH_BYTES)
            return
        trace_id = item.get("trace_id")
        if item.get("type") == "execution":
            self._forget(trace_id)
            self._execs[trace_id] = data
            self._exec_bytes += len(data)
            while len(self._execs) > MAX_TRACES or self._exec_bytes > MAX_TRACE_BYTES:
                self._forget(next(iter(self._execs)))
        count, size = self._cost(item, data)
        if self._pending and (
            self._count + count > MAX_BATCH_ITEMS or self._size + size > MAX_BATCH_BYTES
        ):
            self._send_pending()
            count, size = self._cost(item, data)
        if not self._pending:
            self._oldest = time.monotonic()
            if self._size + size > MAX_BATCH_BYTES:
                # Too big with its repeat: an earlier batch carried the execution item already.
                self._no_repeat.add(trace_id)
                count, size = 1, len(data)
        self._pending.append((item, data))
        self._present.add(trace_id)
        self._count += count
        self._size += size
        if self._count >= MAX_BATCH_ITEMS:
            self._send_pending()

    def _cost(self, item: Item, data: bytes) -> tuple[int, int]:
        """Items and bytes that adding this item brings to the pending request."""
        count, size = 1, len(data) + (1 if self._pending else 0)
        trace_id = item.get("trace_id")
        if (
            item.get("type") != "execution"
            and trace_id not in self._present
            and trace_id in self._execs
        ):
            count, size = 2, size + len(self._execs[trace_id]) + 1
        return count, size

    def _forget(self, trace_id: Any) -> None:
        data = self._execs.pop(trace_id, None)
        if data is not None:
            self._exec_bytes -= len(data)

    def _send_pending(self) -> None:
        if not self._pending:
            return
        entries, self._pending = self._pending, []
        execs = {t: self._execs[t] for t in self._present - self._no_repeat if t in self._execs}
        for item, _ in entries:
            if item.get("type") == "completion":
                self._forget(item.get("trace_id"))
        self._present, self._no_repeat = set(), set()
        self._size, self._count = len(_HEAD) + len(_TAIL), 0
        self._deliver(entries, execs)

    def _deliver(self, entries: list[Entry], execs: dict[Any, bytes]) -> None:
        users = len(entries)
        try:
            parts = assemble(entries, execs)
            result = self._attempt(_HEAD + b",".join(data for data, _ in parts) + _TAIL, users)
        except Exception as exc:  # counted here, so the other half of a 413 split still leaves
            self.count("dropped", users)
            self._unexpected(exc)
            return
        if result is None:
            return
        status, payload = result
        if status == 200:
            self._accepted(parts, users, payload)
        elif status == 413 and users > 1:
            middle = users // 2
            self._deliver(entries[:middle], execs)
            self._deliver(entries[middle:], execs)
        elif status == 413:
            self._drop(1, "an item still too large for the server (413)")
        elif status == 422:
            self._drop(users, f"the server refused the batch (422 {_title(payload)!r})")
        elif status in {401, 403}:
            log.error(
                "agentops: the server refused the API key (%d); sending is disabled for this "
                "client",
                status,
            )
            self._halt.set()
            self.count("dropped", users)
        else:
            self._drop(users, f"unexpected status {status}")

    def _attempt(self, body: bytes, users: int) -> tuple[int, bytes | None] | None:
        """The final status and body, retrying network errors, 429 and 5xx; None once dropped."""
        retries = 0
        while True:
            if self._halt.is_set():
                self.count("dropped", users)
                return None
            try:
                status, retry_after, payload = self._post(body)
            except httpx.TransportError as exc:
                status, retry_after, payload, failure = 0, None, None, _kind(exc)
            except Exception as exc:
                self._drop(users, f"the request failed ({_kind(exc)})")
                return None
            else:
                failure = f"status {status}"
            if status and status != 429 and status < 500:
                return status, payload
            if retries >= self._max_retries:
                self._drop(users, f"{failure} after {retries} retries")
                return None
            if self._halt.wait(retry_delay(retry_after, retries)):
                continue
            retries += 1
            self.count("retried")

    def _post(self, body: bytes) -> tuple[int, str | None, bytes | None]:
        """Status, Retry-After and, for 200 and 422, the body unless it passes the read cap."""
        if self._http is None or self._http.is_closed:
            self._http = self._client()
        http, aborted = self._http, threading.Event()

        def abort() -> None:
            aborted.set()
            http.close()

        # httpx times each read only, so a server sending a byte at a time needs a total deadline.
        timer = threading.Timer(self._timeout * 3, abort)
        timer.daemon = True
        with contextlib.suppress(RuntimeError):  # no new thread at interpreter exit: no deadline
            timer.start()
        try:
            with http.stream("POST", self._url, content=body) as response:
                payload: bytes | None = None
                # httpx decodes gzip a whole network chunk at a time, past the read cap.
                encoding = response.headers.get("content-encoding", "identity")
                if response.status_code in {200, 422} and encoding.strip().lower() == "identity":
                    payload = b""
                    for chunk in response.iter_bytes():
                        payload += chunk
                        if len(payload) > MAX_RESPONSE_BYTES:
                            payload = None
                            break
                return response.status_code, response.headers.get("retry-after"), payload
        except Exception:
            if aborted.is_set():
                raise httpx.ReadTimeout("the request passed its deadline") from None
            raise
        finally:
            timer.cancel()

    def _accepted(self, parts: list[tuple[bytes, bool]], users: int, payload: bytes | None) -> None:
        try:
            rejected = json.loads(payload or b"")["rejected"]
            by_code: dict[str, list[str]] = {}
            indexes = set()
            for entry in rejected:
                index = entry["index"]
                if type(index) is not int or not 0 <= index < len(parts):
                    raise ValueError("index")
                if parts[index][1]:
                    indexes.add(index)
                by_code.setdefault(str(entry["code"])[:64], []).append(str(entry["detail"])[:200])
        except Exception:
            self._drop(users, "the response could not be read")
            return
        self.count("rejected", len(indexes))
        self.count("sent", users - len(indexes))
        for code, details in by_code.items():
            log.warning(
                "agentops: the server rejected %d item(s): %r (%r)", len(details), code, details[0]
            )

    def _drop(self, users: int, reason: str) -> None:
        self.count("dropped", users)
        log.warning("agentops: dropped %d item(s): %s", users, reason)

    def _finish(self) -> None:
        self._done.set()
        self.count("dropped", len(self._pending))
        self._pending = []
        self._drain()
        if self._http is not None:
            try:
                self._http.close()
            except Exception as exc:
                self._warn_once("close", f"agentops: closing the client failed ({_kind(exc)})")

    def _drain(self) -> None:
        """Drops and counts what is queued once the thread stopped, and releases flush waiters."""
        dropped = 0
        while True:
            try:
                entry = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(entry, threading.Event):
                entry.set()
            else:
                dropped += 1
        self.count("dropped", dropped)


def _left(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _kind(exc: BaseException) -> str:
    # Only the type name: httpx messages can quote the request.
    return type(exc).__name__


def _title(payload: bytes | None) -> str:
    try:
        return str(json.loads(payload or b"")["title"])[:200]
    except Exception:
        return "unreadable"
