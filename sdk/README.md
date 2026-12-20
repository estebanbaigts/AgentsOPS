# agentops

The Python SDK for AgentOps. It records your agent's executions, spans, LLM calls and tool calls as traces. It needs Python 3.10 or later, and its only runtime dependency is `httpx`.

Status: Phase 4 step 1, the core, is done. The SDK builds every item and queues it in memory, but it sends nothing yet: the transport to `POST /api/v1/ingest` arrives in step 2. Until then `flush()` and `shutdown()` do nothing, and once the queue is full (10000 items by default), new items are dropped and counted in `stats()["dropped"]`.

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

The full design, with every option, validation rule and item shape, is in [docs/en/sdk-design.md](../docs/en/sdk-design.md).

## Development

```bash
cd sdk
uv run ruff check .
uv run mypy src tests
uv run pytest
```
