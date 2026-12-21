# Phase 4: Security review

This document covers the security review of Phase 4, the Python SDK. Phase 4 has no numbered gate in [security-model.md](../security-model.md#security-review-gates), but each step gets the same review as a gate: step 1 (SDK core), step 2 (transport) and step 3 (integration against the real backend). The review closes with step 3.

## Step 1: SDK core

Date: 2026-12-20

### Scope

Phase 4 step 1: the `sdk/` package (`pyproject.toml`, `uv.lock` and `src/agentops`: `client.py`, `trace.py`, `context.py`, `ids.py`, `serialize.py`, `redaction.py`, `events.py` and `queue.py`), its tests in `sdk/tests`, and the backend contract tests in `backend/tests/sdk_contract` (`test_ingest_contract.py` and `test_redaction_parity.py`). No dependency was added to the backend. Commits: 8d75320 (code) and 2cb7ce1 (docs).

Nothing is sent yet. The transport, its retries and 413 splitting come in step 2.

### Method

Three reviewers worked with one lens each: the server contract, security and robustness. They reported 16 findings, which come down to 15 distinct problems, since the security and robustness lenses raised the same one. Seven are major and none is critical. The fixer wrote a regression test for each finding and saw it fail on the old code before the fix. The one exception is the backend test `test_hostile_values_are_still_accepted`, which was not run against the old SDK; it covers the cases the reviewers proved with scratch code.

The final gate ran ruff, the ruff format check, strict mypy, the uv lockfile check and the suite under coverage in `sdk/`, on Python 3.15.2 and on 3.10 (149 tests at the time), then the same checks and the full backend suite (1645 tests). It measured about 47 µs per span with `redact=True` and a realistic payload. It then disabled each rule in a scratch copy of the SDK, 93 mutants on the SDK side plus extras on the backend side, and ran the SDK suite and, where relevant, the backend contract suite. Most fixes and the core rules were caught, among them the key checks and the key in logs, the insecure guard, loopback by prefix and by case, userinfo, swallowed or wrapped exceptions, the context binding (a global fails `gather`), pairing, open spans closed `unset`, redaction before truncation, the 256 KiB cap, queue drop counting, cancel, the error span, cycles, depth, NaN, bytes, numeric bounds and the parity checks. The survivors that were real test gaps became five of the gate's findings: the key in `repr`, secrets in names, surrogates in error messages, half of the out of order fix and the parity constants. Six mutants were equivalent. One more survived without being a defect: replacing `put_nowait` with `put(timeout=0.01)` passes every test, so no test proves the call never blocks. Probes against a real `POST /api/v1/ingest` confirmed two more problems. The gate passed the step with 8 minor findings.

The gate fixes closed all 8. Each regression test failed on the old code, or under the mutant it targets, and each mutant was removed after its run.

### Findings

| Severity | Problem | Outcome |
| - | - | - |
| Major | The SDK sent values the server refuses: NUL in metadata or attributes, lone surrogates, and secrets used as dict keys. On the execution item, one bad value made the server answer `unknown_execution` for every later span and the completion, so the whole trace was lost. | Fixed. One scrub pass, run only when the JSON text shows a problem, replaces lone surrogates everywhere and NUL in metadata and attributes. Error text replaces surrogates too. With redaction on, a key that holds a secret becomes the marker, with ` #n` to keep keys unique, inside JSON held in strings as well. |
| Major | Trace, span, `llm_call` and `log_event` names were sent as given, while the server needs 1 to 100 printable chars after stripping. An empty name, a control character, a long name or a non string got the item rejected. | Fixed. `clean_name` removes non printable chars and surrogates, redacts secrets, strips, cuts to 100 chars and falls back to `"unnamed"`. An empty trace name is dropped, and an invalid `agent_name` gives a dummy trace with one WARNING. |
| Major | Attributes went on the start and the end item, and the server keeps the first value stored for a key, so `set_attribute` after the start, or attributes on a `tool_result` closer, were lost. | Fixed. Attributes go only on the item that ends the span. |
| Major | The repr of a plain object was cut at 1000 chars before redaction, so a credential across the cut lost its tail, no longer matched the detectors and went out in clear. | Fixed. A long repr is redacted before it is cut. |
| Major | NamedTuples became bare lists and lost their field names, so key redaction (`password`, `token`, `session`...) could never apply to them. | Fixed for NamedTuple and `SimpleNamespace`, which now use their dict form. Plain objects still go through `repr`, with the detectors only. |
| Major | `to_json()`, documented as never raising, could raise: an int over 4300 digits, a list subclass whose `__iter__` raises, a `__getattr__` that raises. | Fixed. Each node falls back to its repr on any error, ints over 14000 bits become a marker, float subclasses go through `float()`, and `prepare` as a whole falls back to `[agentops:unrepresentable]`. |
| Major | Cycle detection looked only at ancestors and nothing bounded the total, so shared sublists such as `x = [x, x]` repeated n times expanded into 2^n nodes and hung the host. | Fixed. A budget of 200000 nodes stops containers with `[agentops:max_nodes]`. The test hung on the old code. |
| Minor | When spans closed out of order, the reset put back a span already closed, and every later span got it as parent. | Fixed. A span resets the context only when it is the current one, then walks up to the nearest open ancestor. |
| Minor | A generator stopped early by its consumer raised `GeneratorExit`, recorded as an error with a stack, and the trace ended FAILED. | Fixed. The span ends `ok` and the trace COMPLETED, with no error span. |
| Minor | The 256 KiB cap was measured on compact JSON, while the server measures metadata and attributes with jsonb spacing and floats in fixed point, so values the SDK passed were cut by the server. | Fixed. Metadata and attributes are measured with `", "` and `": "`, plus the fixed point overhead when an exponent appears. |
| Minor | A huge finite `latency_ms` raised `OverflowError`, and the whole `llm_call` was dropped with its tokens and cost. | Fixed. Latency is clamped to 7 days. |
| Minor | `repr(client)` and `client.endpoint` showed the raw endpoint, credentials and `?token=` included, even when the guard had refused it. The security and robustness lenses both reported it. | Fixed. `endpoint` is set only after validation and is `''` otherwise, also on a client disabled for another reason. |
| Minor | The guard checked the URL after `urlsplit` had silently dropped tab, CR and LF, but stored the raw string, so such an endpoint passed as loopback. | Fixed. Any char from 0x00 to 0x20, or 0x7f, is refused before parsing, with one ERROR. |
| Minor | About 150 µs per span with a realistic payload and `redact=True`, three times the 50 µs budget, almost all of it in 14 regex searches per string. | Fixed. `classify` is cached, strings under 13 chars skip the detectors, and a prefilter (literal hints plus 4 regexes with no backtracking risk) runs first; the parity tests show the same results. 60 to 66 µs in the fixer's run, about 47 µs in the final gate. |
| Minor | Entering the same span twice overwrote its context token, left the current span pointed at a closed span and duplicated items. | Fixed. A second enter is ignored with one WARNING, and its exit does nothing. |
| Minor (final gate) | `error.type` was the raw class name. An empty or blank name, or one with a newline or a bidi control, got the span end and the completion rejected, and the execution stayed RUNNING until the reaper. | Fixed. The type loses the chars a name loses, without redaction, then is stripped and cut to 128 chars, with `"Error"` as fallback. The `llm_call` error path goes through the same code. |
| Minor (final gate) | `agent_id` was not validated. A non UUID got the execution item rejected, then every item of the trace as `unknown_execution`, with no WARNING. | Fixed. It is parsed as a UUID, and a bad value gives a dummy trace with one WARNING. |
| Minor (final gate) | The test for the key in `repr`, `str` and logs used a refused endpoint, so the client was disabled and never stored the key. A `repr` that printed the key passed every test. | Fixed. The test uses an enabled client and fails under that mutant. |
| Minor (final gate) | No test covered the redaction of secrets in names. Removing it passed everything, while the server rejects such a name. | Fixed. A name holding a secret is in the SDK name test and in the backend hostile values test, and both fail under the mutant. |
| Minor (final gate) | No test raised an exception whose message holds a lone surrogate. Without the replacement, `_close` and `_finish` failed with `UnicodeDecodeError` and the completion was lost. | Fixed. A new test raises `ValueError("caf\udce9")` in a span and in a trace and checks both FAILED completions and the stacks. |
| Minor (final gate) | Only the walk up half of the out of order fix was tested. Without the current span check, closing an outer span reset the context under an inner one that was still open. | Fixed. The test opens a span between the two exits and checks that its parent is the inner span. |
| Minor (final gate) | The parity test compared only the denylist and the detector patterns. The scalar constants could drift with every test green. | Fixed. It also compares `_BENIGN_SUFFIXES`, `_CONTEXT_WORDS`, `_CONTEXT_CHARS`, `_MIN_ENTROPY`, `_CUT_TOKEN_CHARS`, `_CUT_TOKEN.pattern`, `MAX_STRING_SCAN_BYTES` and `MAX_DEPTH`. |
| Minor (final gate) | `test_redaction_parity.py` held the literal AWS example key, against the rule that fake secrets in tests are built by concatenation. | Fixed. It is now `"AKIA" + "IOSFODNN7EXAMPLE"`, and a grep finds no AWS or Stripe key literal in the SDK and contract tests. |

### Verdict

Step 1 (SDK core) passes: no critical finding, and no major finding is still open. The Phase 4 review stays open until step 3.

Tests at the end of the step: 158 SDK tests passing on Python 3.15.2 and on 3.10, 99% coverage of `src/agentops`; 1645 backend tests passing, 101 of them in `tests/sdk_contract`; ruff, ruff format check and strict mypy clean on both packages.

### Residual risks

- Nothing is sent yet. `flush()` and `shutdown()` do nothing, so a client used before step 2 fills its queue and then drops items.
- A secret inside `agent_name` is not redacted, so the server refuses the execution item and loses the trace.
- Plain objects go through `repr`, so key redaction never sees their fields.
- The vendored rules are the server defaults only: no email or phone detection and no tenant keys.
- No test proves that enqueueing never blocks.
- `test_vendored_detectors_stay_linear_on_one_mib` failed once in a full run on a busy machine, then passed alone and in three more full runs. It is a timing test.
- The backend contract tests find the SDK at `../sdk/src` by relative path, so moving the SDK breaks them.
- The full mutation script was not rerun after the gate fixes.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).

## Step 2: SDK transport

Date: 2026-12-21

### Scope

Phase 4 step 2: `sdk/src/agentops/transport.py` (new), `client.py`, the removal of `queue.py` (its sink moved into the transport), the tests in `sdk/tests` (`test_transport.py` is new, `conftest.py`, `test_client.py` and `test_trace.py` changed), `sdk/README.md`, and the backend contract test `backend/tests/sdk_contract/test_ingest_contract.py`. The user removed the `batch_size` and `max_batch_bytes` options on 2026-12-21, so the batch limits are fixed constants. No dependency was added. Commits: 1ddfa1e (code) and 6c8a5b3 (docs).

Integration tests against the real backend come in step 3.

### Method

Three reviewers worked with one lens each: the ingest protocol, the thread lifecycle and security. They reported 13 findings, which come down to 12 distinct problems, since the lifecycle and security lenses both found that a server dripping bytes could hold the sender. Six are major and none is critical. The fixer reproduced all 13, wrote a regression test for each and saw it fail on the old code before the fix.

The final gate ran ruff, the ruff format check, strict mypy, the uv lockfile check and the suite under coverage in `sdk/` (241 tests at the time), on Python 3.10 and in an isolated 3.13 run, then the same checks and the full backend suite (1646 tests). It applied 68 mutants to a scratch copy of the SDK: 59 were killed, among them every fix and every core rule (the byte cut, the execution item repeat and its position, the cache bounds, the retry rules and `Retry-After` forms, the 413 split, the 401 and 403 halt, `follow_redirects`, the fork hook, the finalizer, the deadline timer, no proxy for http). Two survivors were equivalent, one (stats without the lock) cannot be tested deterministically, and six were real test gaps. End to end, it ran the SDK against uvicorn and a test database: three traces, one of them with 150 events so it crossed the 100 item cut, gave `flush(timeout=15)` = `True`, `{"sent": 161, "dropped": 0, "rejected": 0, "retried": 0}` and three ingest POSTs answered 200. A second process that never called `flush` had its trace sent by the `atexit` hook. Reading back with a read key showed the expected statuses, `ValueError` as error type, the tokens and 150 spans, and no `aok_` string appeared in the server log. The gate passed the step with 5 minor findings.

The gate fixes closed four of them, each regression test seen failing first or under its mutant, and left the fifth to the user. The lead deleted the file before the commit (see step 3).

### Findings

| Severity | Problem | Outcome |
| - | - | - |
| Major | The repeated execution item was not counted against the 900_000 byte limit when it opened a new batch, so a big span went out with it, got 413 and was lost. | Fixed. When an empty batch cannot hold the item with its repeat, the item leaves without the repeat, since an earlier batch carried the execution item. |
| Major | On macOS, a forked child that sent anything could crash with SIGSEGV: its new thread built an `httpx.Client` that looked up system proxies, which is not fork safe. | Fixed. The proxy is resolved once, when the client is built, and the thread uses its own `httpx.HTTPTransport`, so httpx never looks up proxies in the thread or in a child. The fork test no longer needs the `no_proxy` workaround. |
| Major | When the thread failed to start (`RuntimeError`, for example at a container's pids limit), the client kept the unstarted thread for good and lost items without counting them. | Fixed. The thread is stored only once it has started. Otherwise the item is dropped and counted with one WARNING, and the next item tries again. |
| Major | A client dropped without `shutdown()` was never garbage collected, because the thread held it, so it leaked a thread and a connection pool. | Fixed. The transport has its own warn once set and never holds the client, and a `weakref.finalize` queues a stop marker: the thread sends what is queued, then stops. |
| Major | `request_timeout` bounds each socket read only, so a server or proxy that dripped bytes held the single sender thread for hours, and every batch behind it. The lifecycle and security lenses both reported it. | Fixed. Each request has a total deadline of three times `request_timeout`. A timer closes the HTTP client, the request counts as a `ReadTimeout`, and it is retried on a new client. |
| Major | With `trust_env` at its default, `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` sent a plain http request, key included, through a proxy in clear, loopback endpoints included. | Fixed. Proxies apply to `https://` endpoints only. |
| Minor | `_shutdown_all` shut clients down one after another from one 2 s budget, so one unreachable endpoint used it all and the next clients lost their items. | Fixed. It queues a flush marker in every client, waits on all of them against one deadline, then shuts each down with the time left. |
| Minor | The fork hook brought back to life clients that the parent had shut down or stopped after a 401 or 403, so a refused key was sent again from every child. | Fixed. A stopped client stays stopped in the child. |
| Minor | `shutdown(timeout)` gave the whole timeout to `flush`, so after a flush timeout the join got 0 s and `shutdown` returned before the last batch was counted. | Fixed. The join always gets at least 0.1 s after the halt. |
| Minor | The execution cache was bounded by count only and kept the item dicts, so execution items of up to 256 KiB each could fill gigabytes. | Fixed. It keeps only the encoded bytes and is also bounded at 64 MiB (`MAX_TRACE_BYTES`). |
| Minor | An endpoint ending in a bare `?` or `#` passed the guard, and the `/api/v1/ingest` path then became its query or fragment. | Fixed. The guard refuses any endpoint that contains `?` or `#`. |
| Minor | A rejected index of JSON `true` passed the integer check as index 1, so a hostile 200 could count a real item as rejected. | Fixed. The check is `type(index) is not int`, and such a reply is unreadable. |
| Minor (final gate) | In a forked child, the parent transport's finalizer stayed attached to the client. Collecting the client there put a stop marker on the parent's queue, whose lock could be held forever, and the child hung. | Fixed. The client keeps the finalizer handle and detaches it before the child builds its new transport. A real `os.fork()` test hung before the fix. |
| Minor (final gate) | An unexpected exception while a batch was sent lost that batch without counting it, so `stats()` undercounted. | Fixed. The guard sits in `_deliver`, so each half of a 413 split is counted on its own; the batch counts in `dropped` with one WARNING per exception type. |
| Minor (final gate) | The 64 KiB read cap applied to decoded bytes after each chunk, so a gzip reply of about 300 KB made the sender allocate about 82 MB. The `Accept-Encoding: identity` header had no test. | Fixed. A 200 or 422 with a `Content-Encoding` other than identity is never read and its batch is dropped. The header is now asserted. |
| Minor (final gate) | Six mutants of required behaviour survived: the cut at exactly 100 items, the 100 item check with a repeat, the read cap, the identity header, the `atexit` registration and the shutdown timeout. | Fixed. A test for each, among them a subprocess that exits without `flush` and a 101 item case that comes out as batches of 1, 99 and 2. Each new test kills its mutant. |
| Minor (final gate) | An untracked file in `sdk/` holds test API keys and an access token, and no ignore rule covers it, so a broad `git add` would commit it. | Deleted by the lead before the commit. Its keys belonged to a throwaway tenant in the local test database. |

### Verdict

Step 2 (SDK transport) passes: no critical finding, and no major finding is still open. The Phase 4 review stays open until step 3.

Tests at the end of the step: 248 SDK tests passing (the SDK venv runs Python 3.10.22, and an isolated 3.10 run passes too), 99% coverage of `src/agentops` (transport 98%); 1646 backend tests passing, 102 of them in `tests/sdk_contract`; ruff, ruff format check and strict mypy clean on both packages.

### Residual risks

- Batches leave in queue order, so a batch under retry holds back the ones behind it, for several minutes with the defaults during an outage.
- Proxy variables are read once, when the client is built, and `NO_PROXY` follows urllib's rules instead of httpx's.
- The deadline timer closes the socket from another thread, which leaves a very narrow CPython race on file descriptor reuse.
- A reply with a `Content-Encoding` other than identity drops its batch.
- Past 10_000 open traces or 64 MiB of execution items, the oldest traces lose the repeated execution item.
- An exception raised while an encoded item is added to a batch would lose it uncounted; no current code path raises there.
- `test_vendored_detectors_stay_linear_on_one_mib[sk-]` failed once on Python 3.15 during the step, then passed twice alone. It is the step 1 timing test, which the transport does not touch.
- The reviewers' scratch scripts were not rerun after the fixes; the regression tests cover the same cases.

The step 1 risk "nothing is sent yet" is closed. The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).

## Step 3: integration against the real backend

Date: 2026-12-21

### Scope

Phase 4 step 3: `backend/tests/sdk_contract/test_live_server.py` (new). The roadmap planned these tests against the dockerised backend, but the backend has no image yet, so on 2026-12-21 the user chose to run them against a real uvicorn server on 127.0.0.1, with the Postgres and Redis of the dev compose stack. The run against the docker image comes with the infra phase. No SDK or backend code changed. Commit: e436735 (tests), then the commit that adds this section.

### Method

The lead wrote and reviewed the tests without a workflow, because the step adds one test file and no production code. A module fixture starts the backend with uvicorn in a subprocess on a free loopback port, against the test database, with the same peppers and master key as the in process app, so the keys made by the test fixtures work on the live server. It waits for `/api/v1/readyz` and stops the server at the end. There are four tests:

- The three traces of the contract test, plus one trace with 150 events and 8 spans of about 200 KB each, about 1.6 MB in all. `flush` returns `True`, and nothing is rejected, dropped or retried. Reading back shows the statuses, error types, tokens, cost, span tree and all 158 spans of the big trace. The server log holds no 413.
- A process that exits without `flush`: the `atexit` hook sends its trace, the process ends in under 15 s, and the trace reads back as COMPLETED.
- A process that crashes with `os._exit` inside a span, right after a `flush`: the trace stays RUNNING until `reap_abandoned` fails it with `abandoned`.
- A well formed key the server does not know: the SDK gets a 401, stops sending, retries nothing and counts its 4 items as dropped.

Each test also checks that its key never appears in the server log. To check the guard on the byte cut, the lead raised `MAX_BATCH_BYTES` to 5_000_000 in the SDK: the first test failed on a 413 in the server log. Raising `MAX_BATCH_ITEMS` to 10_000 went unnoticed, as expected, since the server accepts up to 500 items and the unit tests cover the 100 item cut. The SDK file was restored and checked unchanged. The four tests passed three times in a row.

### Findings

No finding: against the real server, the SDK behaved as the unit and contract tests say.

One correction to step 2: the gate left `sdk/keys.json`, the keys and access token of a throwaway tenant in the local test database. The lead deleted it before the step 2 commit, so it never reached the repository.

### Verdict

Step 3 passes. Steps 1 and 2 had already passed, so the Phase 4 security review is closed: no critical finding, and no major finding is still open. The end of phase checkpoint is the user's call.

Tests at the end of the step: 248 SDK tests, unchanged; 1650 backend tests passing, 106 of them in `tests/sdk_contract`; ruff, ruff format check and strict mypy clean.

### Residual risks

- The integration tests run against uvicorn, not against a docker image of the backend, which does not exist yet. The infra phase has to run them against the image.
- They need the dev compose stack and a free loopback port, like the rest of the backend suite needs the stack.
- The abandoned execution test calls `reap_abandoned` directly with a clock 31 minutes ahead, not through Celery beat.
- The residual risks of steps 1 and 2 still hold.
