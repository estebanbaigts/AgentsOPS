# Python SDK design (`agentops`)

The SDK lives in its own package in `sdk/`, with its own `pyproject.toml` and no dependency on the server code. Its only runtime dependency is `httpx>=0.27,<1`. It supports Python ≥ 3.10, because customers' agents do not all run on 3.12.

Status: Phase 4 builds the SDK in three steps. Step 1, the core, is done: configuration, traces, spans, `llm_call`, `log_event`, serialisation, client side redaction and the in memory queue. Step 2 adds the transport that sends the queue to `POST /api/v1/ingest`. Step 3 runs the integration tests against the real backend and closes the Phase 4 review. Until step 2 lands, the SDK builds every item and queues it, but sends nothing. The sections below say which parts are built and which come in step 2.

The SDK is pure Python, by user decision of 2026-12-20. A Rust SDK would only serve agents written in Rust, or would act as a shared core behind PyO3 bindings. Almost every AI agent runs in Python (LangChain, the OpenAI and Anthropic SDKs, CrewAI), and the SDK only queues events and sends them over HTTP, so a Rust core would cost far more work for a speed gain nobody would notice.

## Goals and non-goals

- A developer instruments an agent with a few lines, and the SDK never crashes or noticeably slows down the host application.
- The SDK does not instrument arbitrary agents automatically. It records what the developer wraps, and the table below is the contract.

| Recorded automatically once you use `client.trace(...)` | Requires explicit instrumentation |
| - | - |
| Execution start and end, total duration | LLM calls: prompt, response, provider, model, tokens (`trace.llm_call(...)` or a span) |
| Final status: COMPLETED; FAILED on exception; FAILED with error type `Cancelled` after `trace.cancel()` | Tool calls, their arguments and results |
| Exception type, message and stack trace raised inside the `with` block | Agent decisions, retries |
| Span timing, nesting and parent/child links for every `trace.span(...)` | Execution input and output (`input=` argument, `trace.set_output(...)`) |
| Exceptions raised inside a span (span marked `error`) | Custom metadata and attributes |

`/ingest` completions accept only COMPLETED and FAILED, and `POST /executions/{id}/cancel` is for members only, so `trace.cancel()` cannot produce CANCELLED. It ends the trace as FAILED with the error `{"type": "Cancelled", "message": "trace.cancel() was called"}`. An exception raised in the same block wins over the cancel.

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

The signatures as built in step 1:

| Object | Members |
| - | - |
| `AgentOps(api_key=None, *, ...)` | The options above. Everything after `api_key` is keyword only. Attributes `enabled` and `endpoint`. |
| `client.trace(agent_name=None, name=None, input=None, metadata=None, agent_id=None)` | Returns a `Trace`. Exactly one of `agent_name` and `agent_id` is required. |
| `client.flush(timeout=None)`, `client.shutdown()` | No op until step 2. |
| `client.stats()` | `{"sent": 0, "dropped": n, "rejected": 0, "retried": 0}` until step 2: only `dropped` counts. |
| `Trace` | `with` or `async with`; `trace_id`, `set_output(value)`, `cancel()`, `span(...)`, `llm_call(...)`, `log_event(...)`. |
| `trace.span(name, kind="custom", input=None, attributes=None, attempt=1)` | Returns a `Span`. |
| `trace.llm_call(name, provider, model, *, input, output, input_tokens, output_tokens, latency_ms, cost_usd, status="ok", error, attributes)` | Everything after `model` is keyword only and defaults to `None`. `error` takes an exception or a string. |
| `trace.log_event(event_type, name, input=None, output=None, attributes=None)` | See the pairing rules below. |
| `Span` | `with` or `async with`; `span_id`, `parent_span_id`, `set_output(value)`, `set_attribute(key, value)`, `set_attributes(dict)`, `set_usage(input_tokens, output_tokens, cost_usd=None)`. |
| `agentops.__version__` | `"0.1.0"` |

`trace_id` and `span_id` are generated when the object is created, so `trace.trace_id` can be read before the `with` block. Dummy objects have `""`.

`log_event` follows these rules, so the specification example behaves predictably:
- `llm_call` and `tool_call` open a span named `name`. A later `llm_response` or `tool_result` with the same `name` closes the most recent open call of the paired kind, with its output and attributes.
- Any other event, or a result with no matching open call, is recorded as a point event: kind `llm_call` or `tool_call` for an unmatched result, the event type itself when it is a server span kind, `custom` otherwise. Point events carry the attribute `log_event.type`, so a custom event keeps its type.
- Spans still open when the trace closes are closed with status `unset`.

### Validation and no-op cases

The constructor raises `ValueError` only for an invalid option value (wrong type or out of range), before any trace exists:

| Option | Accepted values |
| - | - |
| `batch_size` | integer from 1 to 500 |
| `max_batch_bytes` | integer from 1024 to 1,000,000 |
| `flush_interval`, `request_timeout` | finite number of seconds above 0 |
| `max_queue_size` | integer of at least 1 |
| `max_retries` | integer from 0 to 10 |
| `verify` | bool, or a string path to a CA bundle |

Everything else degrades to a no-op instead of raising. The client is disabled and returns dummy traces that accept every call and record nothing, in these cases:
- `enabled=False`, which logs nothing.
- The API key, from the argument or `AGENTOPS_API_KEY`, is missing or does not match `aok_<8 lowercase letters or digits>_<64 hex chars>`: one WARNING, which never shows the value.
- The endpoint is refused by the guard (see Transport security): one ERROR.

`client.trace()` returns a dummy trace with one WARNING when it gets neither or both of `agent_name` and `agent_id`, an `agent_name` that is not a printable string of 1 to 100 chars, or an `agent_id` that does not parse as a UUID. `span()`, `llm_call()` and `log_event()` called outside an open trace are ignored with one WARNING. A span entered a second time is ignored with one WARNING, and its matching exit does nothing.

Values the server would refuse are fixed or dropped. Each fix logs one WARNING per client and per kind, except the `error.type` cleaning and the `latency_ms` clamp, which log nothing:
- Names of traces, spans, `llm_call` and `log_event` lose non printable characters (C0 and C1 controls, line and paragraph separators, bidi controls, lone surrogates), are redacted when `redact=True` (the server refuses a secret in a name), stripped and cut to 100 chars. An empty result becomes `"unnamed"`, and an empty trace name is dropped.
- `error.type` loses the same characters, without redaction, then is stripped and cut to 128 chars, with `"Error"` as fallback.
- Token counts that are not integers or fall outside 0 to 1e8 are dropped.
- `cost_usd` is rounded to 6 decimals, and dropped outside 0 to 1e6.
- An unknown span kind becomes `custom`, and an `attempt` outside 1 to 32767 becomes 1.
- An unknown `llm_call` status becomes `unset`.
- `latency_ms` is clamped to 7 days. A value that is not finite or not above 0 counts as 0.
- `metadata` that is not a dict is dropped.

### Item shapes

Each operation queues `/ingest` items. Keys whose value is `None` are left out. Timestamps are UTC with milliseconds and a `Z`, like `2026-12-20T10:15:01.433Z`.

| Item | Fields |
| - | - |
| execution (trace enter) | `type`, `trace_id`, `agent_name` or `agent_id`, `name`, `started_at`, `input`, `metadata` |
| span start (span enter) | `type: "span"`, `trace_id`, `span_id`, `parent_span_id`, `kind`, `name`, `phase: "start"`, `attempt`, `input`, `start_time` |
| span end (span exit) | the same identity fields, `phase: "end"`, `attempt`, `attributes`, `output`, `usage`, `end_time`, `status` (`ok`, `error` or `unset`), `error: {type, message, stack}` |
| point (`log_event`, trace error span) | identity fields, `phase: "point"`, `input`, `attributes`, `output`, `start_time`, `status`, `error` |
| complete (`llm_call`) | identity fields, `phase: "complete"`, `input`, `attributes` (with `gen_ai.system` and `gen_ai.request.model`), `output`, `usage: {input_tokens, output_tokens, cost_usd}`, `start_time` (now minus `latency_ms`), `end_time`, `status`, `error` |
| completion (trace exit) | `type`, `trace_id`, `status` (`COMPLETED` or `FAILED`), `ended_at`, `output`, `error: {type, message}` |

Attributes go only on the item that ends a span, never on the start item. The server merges attributes so that keys already stored win, so a value changed with `set_attribute` after the start would otherwise be lost. A long running span therefore shows no attributes until it ends.

Completions have no stack field. When an exception leaves the trace block, the stack goes on a point span of kind `error`, named after the exception type, with status `error`. This span is skipped when a span already recorded the same exception object.

A `GeneratorExit`, which a generator gets when its consumer stops early, is a normal end: the span ends `ok` and the trace COMPLETED.

## Internals

- Context propagation (built): a `contextvars` variable holds the current span, so nesting works across asyncio tasks and across threads started with `contextvars.copy_context()`. A span exited in another context leaves the current span alone. When spans close out of order, the context goes back to the nearest ancestor that is still open.
- IDs (built): `trace_id` (32 hex chars) and `span_id` (16 hex chars) come from `secrets.token_hex`. The server keys idempotency on them and generates its own row IDs.
- Queue (built): user code only enqueues, with a non-blocking `put_nowait` into a bounded `queue.Queue`. A full queue drops the new item, counts it in `stats()["dropped"]` and logs one WARNING. `client._drain()` returns the queued items for tests until the transport consumes them.
- Transport (step 2): each client runs one background daemon thread that owns the queue and an `httpx.Client` (`trust_env` left at the httpx default, `follow_redirects=False`). Sync and async code share this transport, so no event loop is needed. Batches go to `POST /api/v1/ingest`. Every batch that contains spans or the completion of a trace also contains that trace's idempotent `execution` item.
- Response handling (step 2) degrades gracefully:

| Response | Behaviour |
| - | - |
| 200 with `rejected` items | Drop only the rejected items, count them in `stats()["rejected"]`, log one WARNING per code (never the payload). Never retried. |
| Network error, 5xx, 429 | Retry the batch with backoff (`Retry-After` honoured), then drop it and count. |
| 413 | Split the batch in half and retry. A single item that is still too large is dropped. |
| 422 (envelope) | Drop the batch and log one WARNING with the problem `title`. |
| 401 / 403 | Disable sending for the client's lifetime and log one ERROR (bad or revoked key). |
| Queue full | Drop the new item and count it. |

  SDK errors never propagate into user code: an internal failure logs one WARNING per kind, never the payload, and the operation is skipped. Exceptions raised by user code inside `with` blocks, `BaseException` included, are recorded and re-raised unchanged with their original traceback.
- Serialisation (built): `prepare()` turns any value into JSON data and never raises. Strings, booleans and `None` pass as is. Floats keep their value, with `"NaN"`, `"Infinity"` and `"-Infinity"` for the others; an int over 14000 bits becomes `[agentops:unrepresentable]`. Dates and times use `isoformat()`, and `UUID`, `Decimal` and paths become strings. Bytes become `[agentops:bytes len=N]`. Mappings become dicts with string keys, and lists, tuples and sets become lists. NamedTuples, dataclasses, `SimpleNamespace` and objects with `model_dump()` become dicts, so key redaction sees their fields. Any other object becomes its `repr`, cut to 1000 chars; with `redact=True`, the redaction runs before the cut. A cycle gives `[agentops:cycle]`, depth 32 gives `[agentops:max_depth]`, and past 200000 nodes containers stop with `[agentops:max_nodes]`. A node that fails to convert becomes its repr, so a hostile value loses only its own field.
- Redaction and size (built): with `redact=True`, redaction runs on the JSON data, then the size is measured. Over 256 KiB, the value is replaced with `{"agentops.truncated": true, "preview": <first 4096 chars of the redacted JSON>}`. Metadata and attributes are measured as jsonb prints them (`", "` and `": "` separators, floats in fixed point), the way the server measures them. Lone surrogates are replaced with U+FFFD everywhere, and NUL in metadata and attributes too. Error messages and stack traces must stay strings, so they are redacted, then cut at 256 KiB.
- Redaction rules (built): the server's default rule set, vendored in `agentops/redaction.py` with no server import: the key denylist with its benign suffixes and protected token keys, the credential detectors, JSON held in strings redacted recursively, depth 32 and a 1 MiB scan limit per string. The server redacts again anyway, because it does not trust the client. The vendored copy differs on purpose in four ways:
  - default config only: no email or phone detection, no tenant keys, and no counts returned;
  - the card detector uses a greedy pattern, because the server's possessive quantifiers need Python 3.11; it finds the same runs and never backtracks;
  - a dict key that holds a secret becomes the redaction marker, with ` #n` added to keep keys unique, because the server refuses a secret in a key;
  - strings under 13 chars, the length of the shortest match, skip the detectors, and a cheap prefilter runs before them.

  `backend/tests/sdk_contract/test_redaction_parity.py` keeps both copies in sync: it compares the rule tables and constants, and runs the server's own redaction cases through the SDK.
- Transport security (built): the endpoint guard refuses an endpoint that is not a string, holds a space or a control character, does not parse, is not `http` or `https` with a host, holds credentials (`user:pass@`), or has a query or fragment. Plain `http://` is refused unless the host is exactly `localhost`, `127.0.0.1` or `::1` (any case), or `allow_insecure=True` is set, in which case it logs one WARNING. A trailing slash is stripped and a path prefix is allowed. `client.endpoint` is set only once the endpoint is accepted, so a refused endpoint never shows in `repr`, and a disabled client shows `''`. The API key is never in `repr`, `str` or logs.
- Fork safety (step 2): the transport restarts lazily after `os.fork()` (detected by a PID check), so gunicorn and Celery prefork workers never share a dead thread.

## Testing plan

- Unit (step 1, 158 tests in `sdk/tests`, 99% coverage of `src/agentops`, green on Python 3.10 and 3.15): construction and option bounds, the API key and its absence from `repr`, `str` and logs, the insecure endpoint guard, no-op mode, queue overflow, item shapes, re-raise with the original traceback, cancel, context nesting (threads with `copy_context`, `asyncio.gather`, out of order close, span reuse), `log_event` pairing, name and value cleaning, serialisation of hostile values, redaction before truncation, and the vendored detectors in linear time on 1 MiB inputs.
- Backend contract (step 1, 101 tests in `backend/tests/sdk_contract`): every item the SDK builds validates against `IngestItem` and is accepted by a real `POST /api/v1/ingest`, hostile values included, and reading back through the API shows the expected statuses, error types, tokens and span tree. The redaction parity tests make up the rest. These tests load the SDK from `../sdk/src` by relative path.
- Transport tests with `httpx.MockTransport` (step 2): every row of the response table, batch splitting, ordering, the backoff schedule, and the execution item repeated per batch.
- Integration (step 3, end of the Phase 4 review): the SDK against the real backend in docker compose. Read the trace tree, tokens, cost, failure status and the abandoned-execution outcome back through the API.
