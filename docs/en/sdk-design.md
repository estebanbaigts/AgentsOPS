# Python SDK design (`agentops`)

The SDK lives in its own package in `sdk/`, with its own `pyproject.toml` and no dependency on the server code. Its only runtime dependency is `httpx>=0.27,<1`. It supports Python ≥ 3.10, because customers' agents do not all run on 3.12.

Status: Phase 4 builds the SDK in three steps. Step 1, the core, is done: configuration, traces, spans, `llm_call`, `log_event`, serialisation, client side redaction and the in memory queue. Step 2, the transport, is done too: one background thread per client sends the queue to `POST /api/v1/ingest`. Step 3 is done as well: integration tests run the SDK against a real uvicorn server, and the Phase 4 review is closed.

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

client.flush(timeout=5)   # True once everything queued before the call is sent or dropped
client.shutdown()         # flushes for up to 5 s, then stops the thread; an atexit hook also does it
client.stats()            # {"sent": ..., "dropped": ..., "rejected": ..., "retried": ...}
```

The user removed `batch_size` and `max_batch_bytes` on 2026-12-21: the batch limits are now fixed at 100 items and 900_000 bytes per request (see [Batches](#batches)). Passing either option raises `TypeError`.

The signatures as built:

| Object | Members |
| - | - |
| `AgentOps(api_key=None, *, ...)` | The options above. Everything after `api_key` is keyword only. Attributes `enabled` and `endpoint`. |
| `client.trace(agent_name=None, name=None, input=None, metadata=None, agent_id=None)` | Returns a `Trace`. Exactly one of `agent_name` and `agent_id` is required. |
| `client.flush(timeout=None) -> bool` | `True` once every item queued before the call is sent or dropped, `False` when the timeout passes first. It never raises: a timeout that is not a number gives `False`. It returns `True` at once on a disabled client or before the first item, and it is safe to call from many threads. |
| `client.shutdown(timeout=5.0) -> None` | Flushes for up to `timeout`, then stops the thread and closes its HTTP client. A second call is harmless, and items added afterwards are dropped and counted. |
| `client.stats()` | `{"sent", "dropped", "rejected", "retried"}`, see [Stats](#stats). All zero on a disabled client. |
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

- Context propagation: a `contextvars` variable holds the current span, so nesting works across asyncio tasks and across threads started with `contextvars.copy_context()`. A span exited in another context leaves the current span alone. When spans close out of order, the context goes back to the nearest ancestor that is still open.
- IDs: `trace_id` (32 hex chars) and `span_id` (16 hex chars) come from `secrets.token_hex`. The server keys idempotency on them and generates its own row IDs.
- Queue: user code only enqueues, with a non-blocking `put_nowait` into a bounded `queue.Queue` of `max_queue_size` entries. A full queue drops the new item, counts it in `stats()["dropped"]` and logs one WARNING per client.
- Never raising: SDK errors never propagate into user code. An internal failure logs one WARNING per kind, never the payload, and the operation is skipped. Exceptions raised by user code inside `with` blocks, `BaseException` included, are recorded and re-raised unchanged with their original traceback.
- Serialisation: `prepare()` turns any value into JSON data and never raises. Strings, booleans and `None` pass as is. Floats keep their value, with `"NaN"`, `"Infinity"` and `"-Infinity"` for the others; an int over 14000 bits becomes `[agentops:unrepresentable]`. Dates and times use `isoformat()`, and `UUID`, `Decimal` and paths become strings. Bytes become `[agentops:bytes len=N]`. Mappings become dicts with string keys, and lists, tuples and sets become lists. NamedTuples, dataclasses, `SimpleNamespace` and objects with `model_dump()` become dicts, so key redaction sees their fields. Any other object becomes its `repr`, cut to 1000 chars; with `redact=True`, the redaction runs before the cut. A cycle gives `[agentops:cycle]`, depth 32 gives `[agentops:max_depth]`, and past 200000 nodes containers stop with `[agentops:max_nodes]`. A node that fails to convert becomes its repr, so a hostile value loses only its own field.
- Redaction and size: with `redact=True`, redaction runs on the JSON data, then the size is measured. Over 256 KiB, the value is replaced with `{"agentops.truncated": true, "preview": <first 4096 chars of the redacted JSON>}`. Metadata and attributes are measured as jsonb prints them (`", "` and `": "` separators, floats in fixed point), the way the server measures them. Lone surrogates are replaced with U+FFFD everywhere, and NUL in metadata and attributes too. Error messages and stack traces must stay strings, so they are redacted, then cut at 256 KiB.
- Redaction rules: the server's default rule set, vendored in `agentops/redaction.py` with no server import: the key denylist with its benign suffixes and protected token keys, the credential detectors, JSON held in strings redacted recursively, depth 32 and a 1 MiB scan limit per string. The server redacts again anyway, because it does not trust the client. The vendored copy differs on purpose in four ways:
  - default config only: no email or phone detection, no tenant keys, and no counts returned;
  - the card detector uses a greedy pattern, because the server's possessive quantifiers need Python 3.11; it finds the same runs and never backtracks;
  - a dict key that holds a secret becomes the redaction marker, with ` #n` added to keep keys unique, because the server refuses a secret in a key;
  - strings under 13 chars, the length of the shortest match, skip the detectors, and a cheap prefilter runs before them.

  `backend/tests/sdk_contract/test_redaction_parity.py` keeps both copies in sync: it compares the rule tables and constants, and runs the server's own redaction cases through the SDK.
- Transport security: the endpoint guard refuses an endpoint that is not a string, holds a space or a control character, does not parse, is not `http` or `https` with a host, holds credentials (`user:pass@`), or contains `?` or `#` (a bare `?` or `#` would swallow the `/api/v1/ingest` path appended to it). Plain `http://` is refused unless the host is exactly `localhost`, `127.0.0.1` or `::1` (any case), or `allow_insecure=True` is set, in which case it logs one WARNING. A trailing slash is stripped and a path prefix is allowed. `client.endpoint` is set only once the endpoint is accepted, so a refused endpoint never shows in `repr`, and a disabled client shows `''`. The API key travels only in the `Authorization` header, and it is never in `repr`, `str` or logs. The thread follows no redirects, so the key never goes to another host.

## Transport

Built in step 2, in `agentops/transport.py`.

### Sending thread

- Each enabled client gets one `Transport`, and its daemon thread starts with the first item. A disabled client never gets a transport or a thread. Sync and async code share the same thread, so no event loop is needed. When the thread cannot start (a thread limit, or interpreter exit), the item is dropped and counted with one WARNING, and the next item tries again.
- The thread builds its own `httpx.Client` with `follow_redirects=False`, `request_timeout` for each connect, read and write, and an `httpx.HTTPTransport` of its own, so httpx never looks up proxies itself (see [Proxies](#proxies)). Every request carries four headers: `Authorization: Bearer <key>`, `Content-Type: application/json`, `User-Agent: agentops-python/<version>` and `Accept-Encoding: identity`, so a compressed reply cannot expand past the read cap.
- TLS: `verify=True` checks certificates against the certifi bundle, or against `SSL_CERT_FILE` or `SSL_CERT_DIR` when one is set. A path becomes `ssl.create_default_context(cafile=path)`, since httpx deprecates passing a string. The path is read when the thread starts, and a bad path logs one WARNING and disables sending. `verify=False` turns the check off.
- With nothing pending, the thread blocks on the queue with no timeout. Once an item is pending, it waits only until `flush_interval` has passed since the oldest unsent item.
- Each item is encoded once, as compact JSON (`ensure_ascii=False`, `allow_nan=False`). The request body is the envelope `{"items": [...]}` that the server's `Batch` schema and [api-contract.md](api-contract.md) require.
- httpx times each read on its own, so a server that sends a byte at a time could hold a request for hours. Each request therefore also has a total deadline of three times `request_timeout`: when it passes, a timer closes the HTTP client, the request counts as a network error and is retried on a new client.
- An unexpected exception in the thread logs one WARNING per exception type, and the thread keeps running. When it is raised while a batch is being sent, that batch is dropped and counted. Logs carry the exception type name only, never `str(exc)`, because httpx messages can quote the request.

### Batches

The limits are fixed: at most 100 items (`MAX_BATCH_ITEMS`) and 900_000 bytes (`MAX_BATCH_BYTES`) per request, envelope included, below the server's 1 MiB limit. Both limits count every item in the request, repeated execution items included, so 100 is a true cap per request. The thread cuts a batch when:
- the next item, plus its repeated execution item when it needs one, would go past 100 items or 900_000 bytes;
- the batch reaches 100 items;
- `flush_interval` has passed since its oldest item;
- a flush or stop marker arrives.

An item over 900_000 bytes on its own, envelope included, is dropped and counted with one WARNING. An item that fits alone but not with its repeated execution item leaves without the repeat, since an earlier batch carried the execution item already.

### Execution item repetition

Every batch that carries spans or the completion of a trace also carries that trace's idempotent `execution` item, just before the trace's first item in the batch, so a lost earlier batch never orphans later spans. The thread keeps the encoded execution items in a cache of at most 10_000 traces (`MAX_TRACES`) and 64 MiB (`MAX_TRACE_BYTES`), and evicts the oldest first. When a batch is cut, it takes a snapshot of the execution items its traces need, then the cache forgets the traces whose completion is in that batch. Retries and 413 halves repeat the execution items from that snapshot. Past either bound, the oldest open traces lose the repeat and rely on their execution item being stored already; a shortcut comment in the code says so.

### Ordering and head of line blocking

One thread sends one batch at a time, in queue order, so the items of a trace never change order. The cost is head of line blocking: a batch under retry holds back every batch behind it. With the defaults (5 retries, `Retry-After` capped at 60 s, a 15 s deadline per request), one batch can hold the queue for several minutes while the server is down, and once `max_queue_size` is reached, new items are dropped and counted.

### Responses

| Response | Behaviour |
| - | - |
| 200 | Accepted items count in `sent`. Items listed in `rejected` count in `rejected` and are never retried. One WARNING per rejection code and per response shows the code and the first detail, never the payload. A rejected repeated execution item is not counted. |
| 200 that cannot be read: invalid JSON, a `rejected` index that is not an integer (`true` included) or out of range, a body over 64 KiB (`MAX_RESPONSE_BYTES`), or a `Content-Encoding` other than identity | Drop the batch, count it in `dropped`, log one WARNING. |
| Network error, 429, 5xx | Retry up to `max_retries` times, then drop the batch and count it. Each retry counts in `retried`. The wait is `Retry-After` when it holds 1 to 6 digits, capped at 60 s. Otherwise (missing, negative, decimal, HTTP date, longer) it is exponential backoff with full jitter: a random delay between 0 and min(30, 0.5 × 2^retry) s. A shutdown cuts the wait short. |
| 413 | Split the batch in half, recursively, each half with its repeated execution items. A single item that is still refused is dropped and counted, with one WARNING. |
| 422 | Drop the batch and count it, with one WARNING that shows only the problem `title`. The body is read under the same cap and encoding rule as a 200. |
| 401 / 403 | One ERROR (bad or revoked key). The thread stops, and the batch, everything queued and every later item are dropped and counted. `client.enabled` stays `True`, so items are still built. |
| Any other status, 3xx included since redirects are not followed | Drop the batch and count it, with one WARNING. |
| Queue full | Drop the new item and count it. |

### Flush, shutdown and exit

- `flush(timeout)` puts a marker in the queue and waits until the thread reaches it, which happens once everything queued before it is sent or dropped. When the queue is full, it waits for room until the deadline. When the thread has already stopped, the remaining items are dropped and counted, and `flush` returns `True`.
- `shutdown(timeout=5.0)` flushes for up to `timeout`, sets the halt flag, wakes the thread and joins it for the time left, at least 0.1 s, so the thread can count its last batch before `shutdown` returns. When the thread exits, it drops and counts what is left and closes the HTTP client.
- At exit, one `atexit` hook, registered once per process, shuts down every live client from a shared 2 s budget. It holds the clients in a `weakref.WeakSet`, so registering never keeps a client alive. It first queues a flush marker in every client and waits on all of them against the one deadline, then shuts each client down with the time left, so one slow endpoint cannot use up the budget of the others.
- The thread never holds the client, so a client dropped without `shutdown()` is garbage collected. A `weakref.finalize` then queues a stop marker: the thread sends what is queued and stops. If the queue is full, the thread stops after its current request instead, and what is still queued counts as dropped.

### Fork safety

After `os.fork()`, an `os.register_at_fork(after_in_child=...)` hook gives every live client in the child a new lock and a new `Transport`: empty queue, zero stats, no thread and no HTTP client. It detaches the parent transport's finalizer first, so the child never touches the parent's queue or its lock, and it replaces the registry lock too. A client that was shut down, or stopped by a 401 or 403, stays stopped in the child. `enqueue` also compares the PID, as a fallback when the hook did not run. The parent keeps sending its own items, so gunicorn and Celery prefork workers each send their own.

### Proxies

The proxy is resolved once, when the client is built, with `urllib.request.getproxies()` (`HTTPS_PROXY`, `ALL_PROXY`) and `proxy_bypass` (`NO_PROXY`), and only for an `https://` endpoint. When the environment sets no proxy variable at all, urllib reads the system proxy settings instead on macOS and Windows. A plain `http://` request never goes through a proxy, since the proxy would read the key. httpx therefore never looks up system proxies in the thread or in a forked child, where that lookup crashed on macOS. The cost: proxy variables changed after the client is built are ignored, and `NO_PROXY` follows urllib's matching rules instead of httpx's.

### Stats

`stats()` returns `sent`, `dropped`, `rejected` and `retried`, counted under a lock. The first three count user items only, never repeated execution items. `retried` counts retries, not items.

## Testing plan

- Unit (248 tests in `sdk/tests`, 99% coverage of `src/agentops`, green on Python 3.10). Step 1 covers construction and option bounds, the API key and its absence from `repr`, `str` and logs, the insecure endpoint guard, no-op mode, queue overflow, item shapes, re-raise with the original traceback, cancel, context nesting (threads with `copy_context`, `asyncio.gather`, out of order close, span reuse), `log_event` pairing, name and value cleaning, serialisation of hostile values, redaction before truncation, and the vendored detectors in linear time on 1 MiB inputs. Step 2 adds `test_transport.py`, with a recording `httpx.MockTransport` and a loopback server: every row of the response table, the batch cuts, the execution item repeat and its cache bounds, ordering, the backoff schedule and the `Retry-After` forms, the total deadline against a server that drips bytes, flush and shutdown timeouts, the `atexit` hook in a subprocess, the finalizer, a real `os.fork()`, and proxies.
- Backend contract (102 tests in `backend/tests/sdk_contract`): every item the SDK builds validates against `IngestItem` and is accepted by a real `POST /api/v1/ingest`, hostile values included, and reading back through the API shows the expected statuses, error types, tokens and span tree. Since step 2, `test_sdk_transport_sends_through_the_real_route` sends through the real transport, with a trace split across two flushes so the execution item is really repeated. The redaction parity tests make up the rest. These tests load the SDK from `../sdk/src` by relative path.
- Integration (step 3, 4 more tests in `backend/tests/sdk_contract/test_live_server.py`): the SDK against a real uvicorn server on 127.0.0.1, with the Postgres and Redis of the dev compose stack. The backend has no docker image yet, and the infra phase will run the same tests against it. They read back the trace tree, tokens, cost, failure status and all spans of a trace of about 1.6 MB, and check that no request got a 413. They also cover a process that exits without `flush`, a process that crashes in the middle of a trace (the abandoned execution reaper then fails it), and a key the server does not know.
