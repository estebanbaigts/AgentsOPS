"""Trace and Span: sync and async context managers that enqueue /api/v1/ingest items."""

import contextlib
import functools
import math
import re
import threading
import traceback
from collections.abc import Callable
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from agentops import events
from agentops.context import current_span
from agentops.ids import before, iso, new_span_id, new_trace_id, now
from agentops.redaction import redact_text
from agentops.serialize import UNREPRESENTABLE, prepare, prepare_text

if TYPE_CHECKING:
    from agentops.client import AgentOps

STATUSES = frozenset({"ok", "error", "unset"})
MAX_TOKENS = 100_000_000
MAX_COST_USD = 1_000_000
MAX_ATTEMPT = 32767
MAX_LATENCY_MS = 7 * 24 * 3600 * 1000
MAX_NAME = 100
# What the server Name type refuses, plus lone surrogates that strict UTF-8 refuses.
_NOT_PRINTABLE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)
F = TypeVar("F", bound=Callable[..., Any])


def _guard(fn: F) -> F:
    """SDK failures never reach user code: log one WARNING per kind, never the payload."""

    @functools.wraps(fn)
    def wrapper(self: "Trace | Span", *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:
            self._client.warn_once(
                f"internal:{fn.__name__}:{type(exc).__name__}",
                f"agentops: {fn.__name__} failed internally ({type(exc).__name__}); skipped",
            )
            return None

    return cast("F", wrapper)


def _drop_none(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if v is not None}


def valid_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value.strip()) <= MAX_NAME
        and not _NOT_PRINTABLE.search(value)
    )


def clean_name(client: "AgentOps", value: object) -> str:
    """A name the server accepts (printable, stripped, 1 to 100 chars, no secret) or ""."""
    try:
        text = "" if value is None else value if isinstance(value, str) else str(value)
    except Exception:
        text = ""
    clean = _NOT_PRINTABLE.sub("", text)
    if client.redact:
        clean = redact_text(clean)
    clean = clean.strip()[:MAX_NAME].strip()
    if clean != value:
        client.warn_once(
            "name", "agentops: a name was not a printable string of 1 to 100 chars; cleaned"
        )
    return clean


def _message(exc: BaseException) -> str:
    try:
        return str(exc)
    except Exception:
        return UNREPRESENTABLE


class Span:
    """One operation inside a trace. A dummy (live=False) accepts every call and records nothing."""

    def __init__(
        self,
        trace: "Trace",
        live: bool,
        *,
        name: str = "",
        kind: str = "custom",
        input: Any = None,
        attributes: dict[str, Any] | None = None,
        attempt: int = 1,
    ) -> None:
        self._trace = trace
        self._client = trace._client
        self._live = live
        self.span_id = new_span_id() if live else ""
        self.parent_span_id: str | None = None
        self.name = (clean_name(self._client, name) or "unnamed") if live else ""
        self.kind = kind
        self.attempt = attempt
        self._input = input
        self._attributes: dict[str, Any] = dict(attributes or {})
        self._output: Any = None
        self._usage: dict[str, Any] | None = None
        self._token: Any = None
        self._outer: Span | None = None
        self._entered = False
        self._reentered = 0
        self._closed = False

    def __enter__(self) -> "Span":
        self._open(bind=True)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._close(exc, tb)

    async def __aenter__(self) -> "Span":
        return self.__enter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.__exit__(exc_type, exc, tb)

    def set_output(self, value: Any) -> None:
        self._output = value

    @_guard
    def set_attribute(self, key: str, value: Any) -> None:
        self._attributes[str(key)] = value

    @_guard
    def set_attributes(self, attributes: dict[str, Any]) -> None:
        self._attributes.update({str(k): v for k, v in attributes.items()})

    @_guard
    def set_usage(
        self, input_tokens: int | None, output_tokens: int | None, cost_usd: float | None = None
    ) -> None:
        self._usage = self._trace._usage(input_tokens, output_tokens, cost_usd)

    def _emit(self, phase: str, **fields: Any) -> None:
        redact = self._client.redact
        base = {
            "type": "span",
            "trace_id": self._trace.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "kind": self.kind,
            "name": self.name,
            "phase": phase,
            "attempt": self.attempt,
            "input": prepare(self._input, redact) if phase != "end" else None,
            # The server keeps the first value stored for a key, so attributes go on the last event.
            "attributes": (
                prepare(self._attributes, redact, jsonb=True)
                if self._attributes and phase != "start"
                else None
            ),
        }
        if phase != "start":
            base |= {"output": prepare(self._output, redact), "usage": self._usage}
        self._client.enqueue(_drop_none(base | fields))

    @_guard
    def _open(self, bind: bool) -> None:
        if not self._live:
            return
        if self._entered:
            self._client.warn_once("span_reuse", "agentops: a span can be entered only once")
            self._reentered += 1
            return
        self._entered = True
        if not self._trace._usable("span"):
            self._live = False
            return
        parent = self._outer = current_span.get()
        if parent is not None and parent._trace is self._trace:
            self.parent_span_id = parent.span_id
        if bind:
            self._token = current_span.set(self)
        self._trace._register(self)
        self._emit("start", start_time=iso(now()))

    @_guard
    def _close(self, exc: BaseException | None, tb: TracebackType | None) -> None:
        if self._reentered:
            self._reentered -= 1
            return
        token, self._token = self._token, None
        # Otherwise exited in another context or out of order: the current span stays.
        if token is not None and current_span.get() is self:
            with contextlib.suppress(ValueError):
                current_span.reset(token)
            restored = current_span.get()
            while restored is not None and restored._closed:
                restored = restored._outer
            if restored is not current_span.get():
                current_span.set(restored)
        if not self._live:
            return
        # A generator stopped early by its consumer is a normal end, not a failure.
        if exc is None or isinstance(exc, GeneratorExit):
            self._end("ok")
            return
        self._trace._recorded = exc
        self._end("error", self._trace._error(exc, tb, stack=True))

    def _end(self, status: str, error: dict[str, Any] | None = None) -> None:
        if not self._trace._unregister(self):
            return
        self._emit("end", end_time=iso(now()), status=status, error=error)

    def _point(self, phase: str, start: datetime, end: datetime, status: str, **extra: Any) -> None:
        """A finished operation in one item: phase point or complete."""
        parent = current_span.get()
        if parent is not None and parent._trace is self._trace:
            self.parent_span_id = parent.span_id
        times = {"start_time": iso(start)} | ({"end_time": iso(end)} if phase == "complete" else {})
        self._emit(phase, status=status, **times, **extra)


class Trace:
    """One execution. Use it with "with" or "async with"; a dummy (live=False) records nothing."""

    def __init__(
        self,
        client: "AgentOps",
        live: bool,
        *,
        agent_name: str | None = None,
        agent_id: str | None = None,
        name: str | None = None,
        input: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._live = live
        self.trace_id = new_trace_id() if live else ""
        self._agent = {"agent_name": agent_name, "agent_id": agent_id}
        self.name = (clean_name(client, name) or None) if live and name is not None else name
        self._input = input
        self._metadata = metadata
        self._output: Any = None
        self._cancelled = False
        self._state = "new"
        self._lock = threading.Lock()
        self._open: dict[str, Span] = {}
        self._events: list[Span] = []
        self._recorded: BaseException | None = None

    def __enter__(self) -> "Trace":
        self._start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._finish(exc, tb)

    async def __aenter__(self) -> "Trace":
        return self.__enter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.__exit__(exc_type, exc, tb)

    def set_output(self, value: Any) -> None:
        self._output = value

    def cancel(self) -> None:
        """Ends the trace as FAILED with error type Cancelled: /ingest has no CANCELLED status."""
        self._cancelled = True

    def span(
        self,
        name: str,
        kind: str = "custom",
        input: Any = None,
        attributes: dict[str, Any] | None = None,
        attempt: int = 1,
    ) -> Span:
        try:
            if not self._usable("span"):
                return Span(self, live=False)
            kind, attempt = self._kind(kind), self._attempt(attempt)
            return Span(
                self,
                True,
                name=name,
                kind=kind,
                input=input,
                attributes=attributes,
                attempt=attempt,
            )
        except Exception as exc:
            self._client.warn_once(
                f"internal:span:{type(exc).__name__}", "agentops: span() failed internally"
            )
            return Span(self, live=False)

    @_guard
    def llm_call(
        self,
        name: str,
        provider: str,
        model: str,
        *,
        input: Any = None,
        output: Any = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        latency_ms: float | None = None,
        cost_usd: float | None = None,
        status: str = "ok",
        error: BaseException | str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """One finished LLM call, sent as a single phase complete span."""
        if not self._usable("llm_call"):
            return
        end = now()
        latency = float(latency_ms or 0)
        start = before(
            end, min(latency, MAX_LATENCY_MS) if math.isfinite(latency) and latency > 0 else 0
        )
        attrs = {**(attributes or {}), "gen_ai.system": provider, "gen_ai.request.model": model}
        span = Span(self, True, name=name, kind="llm_call", input=input, attributes=attrs)
        span._output = output
        span._usage = self._usage(input_tokens, output_tokens, cost_usd)
        if status not in STATUSES:
            self._client.warn_once("status", "agentops: unknown llm_call status; sent as unset")
            status = "unset"
        span._point("complete", start, end, status, error=self._llm_error(error))

    @_guard
    def log_event(
        self,
        event_type: str,
        name: str,
        input: Any = None,
        output: Any = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        if self._usable("log_event"):
            events.log_event(
                self,
                event_type=event_type,
                name=clean_name(self._client, name) or "unnamed",
                input=input,
                output=output,
                attributes=attributes,
            )

    def _new_span(
        self, name: str, kind: str, input: Any, attributes: dict[str, Any] | None
    ) -> Span:
        return Span(self, True, name=name, kind=kind, input=input, attributes=attributes)

    def _usable(self, operation: str) -> bool:
        if self._live and self._state == "open":
            return True
        if self._live:
            self._client.warn_once(
                f"closed:{operation}", f"agentops: {operation} outside an open trace is ignored"
            )
        return False

    def _kind(self, kind: str) -> str:
        if kind in events.KINDS:
            return kind
        self._client.warn_once("kind", "agentops: unknown span kind; recorded as custom")
        return "custom"

    def _attempt(self, attempt: int) -> int:
        if type(attempt) is int and 1 <= attempt <= MAX_ATTEMPT:
            return attempt
        self._client.warn_once("attempt", "agentops: attempt must be 1 to 32767; recorded as 1")
        return 1

    def _usage(
        self, input_tokens: object, output_tokens: object, cost_usd: object
    ) -> dict[str, Any] | None:
        def tokens(value: object) -> int | None:
            ok = isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TOKENS
            return cast("int", value) if ok else None

        cost = None
        if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool):
            # The server keeps 6 decimals and refuses more.
            cost = round(cost_usd, 6) if 0 <= cost_usd <= MAX_COST_USD else None
        raw = {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": cost_usd}
        usage: dict[str, Any] = {
            "input_tokens": tokens(input_tokens),
            "output_tokens": tokens(output_tokens),
            "cost_usd": cost,
        }
        if any(raw[k] is not None and usage[k] is None for k in raw):
            self._client.warn_once("usage", "agentops: invalid usage values were dropped")
        return _drop_none(usage) or None

    def _error(self, exc: BaseException, tb: TracebackType | None, stack: bool) -> dict[str, Any]:
        redact = self._client.redact
        kind = _NOT_PRINTABLE.sub("", type(exc).__name__).strip()[:128] or "Error"
        error = {"type": kind, "message": prepare_text(_message(exc), redact)}
        if stack:
            lines = traceback.format_exception(type(exc), exc, tb)
            error["stack"] = prepare_text("".join(lines), redact)
        return error

    def _llm_error(self, error: BaseException | str | None) -> dict[str, Any] | None:
        if isinstance(error, BaseException):
            return self._error(error, error.__traceback__, stack=True)
        if error is None:
            return None
        return {"type": "Error", "message": prepare_text(str(error), self._client.redact)}

    def _register(self, span: Span) -> None:
        with self._lock:
            self._open[span.span_id] = span

    def _unregister(self, span: Span) -> bool:
        """True for the one caller that closes the span."""
        with self._lock:
            if span._closed:
                return False
            span._closed = True
            self._open.pop(span.span_id, None)
            if span in self._events:
                self._events.remove(span)
            return True

    @_guard
    def _start(self) -> None:
        if not self._live or self._state != "new":
            return
        self._state = "open"
        redact = self._client.redact
        metadata = (
            prepare(self._metadata, redact, jsonb=True) if self._metadata is not None else None
        )
        if metadata is not None and not isinstance(metadata, dict):
            self._client.warn_once("metadata", "agentops: metadata must be a dict; dropped")
            metadata = None
        item = {
            "type": "execution",
            "trace_id": self.trace_id,
            **self._agent,
            "name": self.name,
            "started_at": iso(now()),
            "input": prepare(self._input, redact),
            "metadata": metadata,
        }
        self._client.enqueue(_drop_none(item))

    @_guard
    def _finish(self, exc: BaseException | None, tb: TracebackType | None) -> None:
        if self._state != "open":
            return
        self._state = "closed"
        with self._lock:
            still_open = list(self._open.values())
        for span in still_open:
            span._end("unset")
        error = None
        if exc is not None and not isinstance(exc, GeneratorExit):
            if exc is not self._recorded:
                # /ingest completions carry no stack, so it goes on an error span.
                Span(self, True, name=type(exc).__name__[:100], kind="error")._point(
                    "point", now(), now(), "error", error=self._error(exc, tb, stack=True)
                )
            error = self._error(exc, tb, stack=False)
        elif self._cancelled:
            error = {"type": "Cancelled", "message": "trace.cancel() was called"}
        item = {
            "type": "completion",
            "trace_id": self.trace_id,
            "status": "COMPLETED" if error is None else "FAILED",
            "ended_at": iso(now()),
            "output": prepare(self._output, self._client.redact),
            "error": error,
        }
        self._client.enqueue(_drop_none(item))
