# Python SDK Design (`agentops`)

The SDK lives in its own package in `sdk/`, with its own `pyproject.toml` and no dependency on the server code. Its only runtime dependency is `httpx`. It supports Python ≥ 3.10, because customers' agents do not all run on 3.12.

## Goals and non-goals

- Instrument an agent with a few lines; never crash or noticeably slow down the host application.
- **Not** automatic instrumentation of arbitrary agents. The SDK records what the developer wraps. The table below is the contract.

| Recorded automatically once you use `client.trace(...)` | Requires explicit instrumentation |
|---|---|
| Execution start and end, total duration | LLM calls: prompt, response, provider, model, tokens (`trace.llm_call(...)` or a span) |
| Final status: COMPLETED; FAILED on exception; CANCELLED via `trace.cancel()` | Tool calls, their arguments and results |
| Exception type, message and stack trace raised inside the `with` block | Agent decisions, retries |
| Span timing, nesting and parent/child links for every `trace.span(...)` | Execution input and output (`input=` argument, `trace.set_output(...)`) |
| Exceptions raised inside a span (span marked `error`) | Custom metadata and attributes |

If the process dies before the trace closes, the server marks the execution FAILED (`abandoned`) after the stale timeout.

## Public API

```python
from agentops import AgentOps

client = AgentOps(
    api_key=os.environ["AGENTOPS_API_KEY"],   # read from AGENTOPS_API_KEY if omitted
    endpoint="http://localhost:8000",          # plain http only allowed for loopback hosts
    verify=True,               # TLS verification: bool, or path to a CA bundle (e.g. Caddy's local root CA)
    batch_size=100,            # max items per request
    max_batch_bytes=900_000,   # also flush before the server's 1 MiB limit
    flush_interval=2.0,        # seconds
    max_queue_size=10_000,     # bounded; new items are dropped (and counted) when full
    request_timeout=5.0,
    max_retries=5,             # exponential backoff + full jitter, honours Retry-After
    redact=True,               # client-side redaction before data leaves the process
    enabled=True,              # False -> no-op client (tests, local dev)
    allow_insecure=False,      # required to send to a non-loopback http:// endpoint
)

with client.trace(agent_name="research-agent", name="nightly", input={"q": "..."},
                  metadata={"environment": "development"}) as trace:
    with trace.span("plan", kind="agent_decision") as span:
        span.set_output({"next": "search"})

    with trace.span("web_search", kind="tool_call", input={"query": "..."}) as span:
        span.set_output({"results": []})

    trace.llm_call(name="summarize", provider="anthropic", model="...",
                   input=messages, output=text, input_tokens=812, output_tokens=240,
                   latency_ms=1310)          # sent as one phase="complete" span

    trace.log_event(event_type="tool_call", name="web_search", input={...})    # README example
    trace.log_event(event_type="tool_result", name="web_search", output={...}) # closes the open tool_call
    trace.set_output({"answer": "..."})

# async code: same API
async with client.trace(agent_name="research-agent") as trace:
    async with trace.span("fetch", kind="tool_call"):
        ...

client.flush(timeout=5)   # also registered with atexit
client.shutdown()
client.stats()            # {"sent": ..., "dropped": ..., "rejected": ..., "retried": ...}
```

`log_event` semantics, so the specification example behaves predictably:
- `llm_call` and `tool_call` open a span named `name`. A following `llm_response` or `tool_result` with the same `name` closes the most recent open one.
- Anything else, or a result with no matching open call, is recorded as a point event (kind `custom`, or the matching kind).
- Spans still open when the trace closes are closed with status `unset`.

## Internals

- **Context propagation**: `contextvars` hold the current trace and span. Nesting therefore works across asyncio tasks and across threads started with `contextvars.copy_context()`.
- **IDs**: `trace_id` (32 hex chars) and `span_id` (16 hex chars) come from `secrets.token_hex`. The server keys idempotency on them and generates its own row IDs.
- **Transport**: each client runs one background daemon thread that owns a bounded `queue.Queue` and an `httpx.Client` (`trust_env` left at the httpx default, `follow_redirects=False`). User code only enqueues, with a non-blocking `put_nowait`. The same transport serves sync and async code, so no event loop is needed. Batches go to `POST /api/v1/ingest`. Every batch that contains spans or the completion of a trace also contains that trace's idempotent `execution` item.
- **Response handling** (graceful degradation):

| Response | Behaviour |
|---|---|
| 200 with `rejected` items | Drop only the rejected items, count them in `stats()["rejected"]`, log one WARNING per code (never the payload). Never retried. |
| Network error, 5xx, 429 | Retry the batch with backoff (`Retry-After` honoured), then drop it and count. |
| 413 | Split the batch in half and retry. A single item that is still too large is dropped. |
| 422 (envelope) | Drop the batch and log one WARNING with the problem `title`. |
| 401 / 403 | Disable sending for the client's lifetime and log one ERROR (bad or revoked key). |
| Queue full | Drop the new item and count it. |

  SDK errors never propagate into user code. Exceptions **raised by user code** inside `with` blocks are recorded and **re-raised unchanged**.
- **Redaction**: with `redact=True`, the SDK applies the key-name denylist and the credential-format detectors (the same rule set as the server defaults, vendored as a small module) before enqueueing. The server redacts again regardless, because the client is not trusted.
- **Serialisation and size**: a safe JSON encoder converts non-serialisable objects to a truncated `repr`. Redaction runs **before** truncation of values over 256 KiB.
- **Transport security**: an `http://` endpoint is refused unless the host is `localhost`, `127.0.0.1` or `::1`, or `allow_insecure=True` is set, in which case one warning is logged.
- **Fork safety**: the transport restarts lazily after `os.fork()` (detected by a PID check), so gunicorn and Celery prefork workers never share a dead thread.

## Testing plan

- Unit: context nesting (sync, threads, `asyncio.gather`), `log_event` pairing, redaction, serialisation and truncation order, queue overflow, backoff schedule, no-op mode, the insecure-endpoint guard.
- Transport tests with `httpx.MockTransport`: every row of the response table, batch splitting, ordering, and the execution item repeated per batch.
- Integration (Phase 4 gate): the SDK against the real backend in docker compose. Read the trace tree, tokens, cost, failure status and the abandoned-execution outcome back through the API.
