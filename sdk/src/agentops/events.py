"""log_event pairing: calls open a span, the matching result closes it, anything else is a point."""

from typing import TYPE_CHECKING, Any

from agentops.ids import now

if TYPE_CHECKING:
    from agentops.trace import Trace

OPENERS = frozenset({"llm_call", "tool_call"})
CLOSERS = {"llm_response": "llm_call", "tool_result": "tool_call"}
# The server span kinds.
KINDS = frozenset({"llm_call", "tool_call", "agent_decision", "retry", "error", "custom"})


def log_event(
    trace: "Trace",
    *,
    event_type: str,
    name: str,
    input: Any,
    output: Any,
    attributes: dict[str, Any] | None,
) -> None:
    if event_type in OPENERS:
        span = trace._new_span(name, event_type, input, attributes)
        span._open(bind=False)
        with trace._lock:
            trace._events.append(span)
        return
    kind = CLOSERS.get(event_type)
    if kind is not None:
        with trace._lock:
            match = next(
                (s for s in reversed(trace._events) if s.name == name and s.kind == kind), None
            )
        if match is not None:
            match.set_output(output)
            match.set_attributes(attributes or {})
            match._end("ok")
            return
    kind = kind or (event_type if event_type in KINDS else "custom")
    attrs = {"log_event.type": event_type, **(attributes or {})}
    span = trace._new_span(name, kind, input, attrs)
    span.set_output(output)
    moment = now()
    span._point("point", moment, moment, "ok")
