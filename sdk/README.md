# agentops

The Python SDK for AgentOps. It records your agent's executions, spans, LLM calls and tool calls as traces. It needs Python 3.10 or later, and its only runtime dependency is `httpx`.

Status: Phase 4 steps 1 and 2 are done. The SDK builds every item, queues it in memory and sends it to `POST /api/v1/ingest` from one background thread per client. Integration tests against the real backend come in step 3.

## Install

The package is not on PyPI. Install it from a clone of the repository:

```bash
pip install ./sdk          # from the repository root
uv pip install -e ./sdk    # or editable, with uv
```

## Quick start

```python
from agentops import AgentOps

client = AgentOps()  # reads AGENTOPS_API_KEY, sends to http://localhost:8000

with client.trace(agent_name="research-agent", input={"q": "..."}) as trace:
    with trace.span("web_search", kind="tool_call", input={"query": "..."}) as span:
        span.set_output({"results": []})

    trace.llm_call(
        "summarize", "anthropic", "...", input_tokens=812, output_tokens=240, latency_ms=1310
    )
    trace.set_output({"answer": "..."})
```

The same API works with `async with`. An exception inside a `with` block is recorded and re-raised unchanged, and once the client is built, the SDK itself never raises into your code (the constructor raises `ValueError` only for an invalid option value): a missing or malformed key, or a refused endpoint, logs once and turns the client into a no-op. Plain `http://` is accepted only for `localhost`, `127.0.0.1` and `::1`, unless you pass `allow_insecure=True`; use `https://` elsewhere. With `redact=True`, the default, secrets are redacted before data leaves the process.

## Sending

The first item starts a daemon thread that sends batches of at most 100 items and 900_000 bytes, `flush_interval` seconds (2 by default) after the oldest unsent item, or sooner when a batch is full. These limits are fixed; there is no `batch_size` or `max_batch_bytes` option. Network errors, 429 and 5xx are retried up to `max_retries` times (5 by default) with exponential backoff and full jitter, honouring `Retry-After` up to 60 s. A 413 splits the batch in half, and items the server rejects are counted in `rejected`, never retried. Batches leave in queue order, so a batch under retry holds back the ones behind it: the items of a trace never change order.

Each request has a total deadline of three times `request_timeout`, so a server that answers a byte at a time cannot hold the sender. Proxy variables (`HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`) are read once, when the client is built, and apply to `https://` endpoints only: a plain `http://` request never goes through a proxy, since the proxy would read the key.

```python
client.flush(timeout=5)  # True once everything queued before the call is sent or dropped
client.shutdown()  # flushes for up to 5 s, then stops the thread; later items are dropped
client.stats()  # {"sent": ..., "dropped": ..., "rejected": ..., "retried": ...}
```

`flush` never raises and returns False when the timeout passes first. An `atexit` hook shuts every live client down within a shared 2 s budget, so the interpreter exit is never held for long, and a client you drop without `shutdown()` sends what it queued, then stops its thread. A 401 or 403 means a bad or revoked key: the client logs one ERROR and stops sending for good. After `os.fork()`, the child starts with an empty queue, zero stats and its own thread, and the parent keeps sending its own items.

The full design, with every option, validation rule and item shape, is in [docs/en/sdk-design.md](../docs/en/sdk-design.md).

## Development

```bash
cd sdk
uv run ruff check .
uv run mypy src tests
uv run pytest
```
