# AgentOps: Product specification and system architecture

Status: Phase 1, revised after the architecture review (see [reviews/phase-1-architecture-review.md](reviews/phase-1-architecture-review.md)) and approved. Phase 2 implements the backend foundation: identity, tenancy, agents and the sdk side of executions; the rest arrives in later phases, as [DEVLOG.md](DEVLOG.md) records.

## 1. Product specification

AgentOps is an observability and reliability platform for AI agents. It answers four questions for an engineering team:

1. What did my agent do? A full trace of an execution: LLM calls, tool calls, decisions, retries and errors, with parent/child structure and timing.
2. What did it cost? Tokens and estimated USD cost per call, per execution, per agent and per model, over time.
3. Where does it fail and why? Error distribution, failing steps, stack traces, latency outliers, and alerts on thresholds.
4. Is it getting better or worse? Evaluations (deterministic tests and clearly labelled model-based judgements) compared across executions and over time.

### Personas

| Persona | Needs |
| - | - |
| Agent developer | Instrument an agent with a few lines of SDK code, debug a failing run step by step. |
| Team lead / SRE | Dashboards, alerts on failure rate / latency / cost, history of incidents. |
| Org admin | Users, roles, API keys, retention and redaction policy. |

### Data sources (origins)

Every execution carries an explicit `origin`, shown in the UI and filterable everywhere. The server sets the origin and never accepts it from a client.

| Origin | Produced by | Meaning |
| - | - | - |
| `sdk` | Ingestion API (SDK or direct calls) | Executions of the customer's own agents. Every ingestion route forces this value. |
| `runtime` | AgentOps execution runtime | Server-side declarative workflows (no arbitrary code). |
| `demo` | Deterministic simulation engine | Synthetic data, written only into a tenant flagged `is_demo`. The UI shows a permanent "Demo data" banner in such a tenant and an origin badge on every execution. |

### Acceptance: the final flow

v1 is "done" when an automated end-to-end test against `docker compose` passes these steps in order:

1. Start the stack.
2. Register an account.
3. Register an agent.
4. Instrument a script with the SDK.
5. Run a runtime workflow.
6. Inspect the trace tree and individual spans.
7. Read tokens, latency and cost.
8. Run an evaluation suite.
9. Find the failing executions.
10. Create an alert rule and see it trigger.

The README "Status" table lists a feature only once it is validated.

### Out of scope for v1 (explicitly)

- Executing user-provided code on the server.
- Automatic instrumentation of arbitrary agent frameworks (see [sdk-design.md](sdk-design.md) for what is automatic and what is explicit).
- Search inside encrypted payloads (trade-off T4).
- Email delivery, SSO/SAML, billing.
- Items in the roadmap's Stretch list (webhook notifications, OTLP export, SDK client wrappers, tenant-defined regex redaction rules, critical-path analysis).

## 2. System architecture

The system is a modular monolith plus a worker process, with no microservices. The API image and the worker image are built from the same codebase, so business logic lives in exactly one place.

```mermaid
flowchart LR
  subgraph Client side
    SDK[Python SDK<br/>agentops]
    UI[Web UI<br/>React + Vite]
  end

  subgraph Edge
    PROXY[Caddy<br/>TLS termination]
  end

  subgraph AgentOps backend - one codebase
    API[FastAPI app<br/>api/v1 routers]
    SEC[Security layer<br/>authn, authz, redaction,<br/>encryption, rate limit, audit]
    SVC[Service layer<br/>agents, executions, ingestion,<br/>analytics, evaluations, alerts]
    RT[Execution runtime<br/>declarative workflows]
    PROV[LLM providers<br/>openai, anthropic, mock]
    WK[Celery worker + beat<br/>runtime runs, evaluations,<br/>alert eval, reapers, retention]
  end

  subgraph Data - private network only
    PG[(PostgreSQL 16<br/>RLS enabled)]
    RD[(Redis 7<br/>broker, rate limits, caches)]
  end

  SDK ==>|HTTPS + API key| PROXY
  UI ==>|HTTPS + JWT| PROXY
  PROXY ==> API
  API ==> SEC ==> SVC
  SVC ==> PG
  SVC ==>|enqueue ids only| RD
  WK ==>|consume| RD
  WK ==> SVC
  SVC ==> RT ==> PROV
  SEC ==> RD
```

### Backend module layout

```
backend/src/agentops_server/
  core/          config (pydantic-settings), logging (structlog JSON), errors, ids, clock
  db/            engines (app + auth roles), tenant-scoped session, base model, alembic migrations
  security/      passwords (argon2id), tokens (JWT + refresh rotation), api_keys,
                 crypto (envelope encryption), redaction/, rate_limit, audit, rbac
  domain/        pure logic, no I/O: execution state machine, span merge rules, cost
                 calculation, evaluators, alert rule evaluation, trace tree building
  modules/
    auth/        register, login, refresh, invitations
    tenants/     members, roles, settings (retention, redaction, allowed providers)
    agents/
    executions/  executions + spans (traces), ingestion
    llm/         provider abstraction + pricing
    runtime/     workflow definitions, runner (timeouts, retries, cancellation)
    analytics/
    evaluations/
    alerts/
    demo/        deterministic simulation engine
  worker/        celery app, asyncio bridge, task wrappers (thin: call services), beat schedule
  cli.py         operator commands (demo seed, key rotation)
  main.py        app factory, middleware, exception handlers
```

Rules:
- Routers do HTTP only: parse, authorize via a dependency, call a service, shape the response.
- Services own transactions and orchestration. They take a `TenantContext` and never read the tenant from the payload.
- Domain functions are pure and carry most unit tests.
- Celery tasks are thin wrappers. They receive IDs only, open a tenant-scoped session and call the same services the API uses.

### Request lifecycle

1. Caddy terminates TLS and forwards to uvicorn, whose `forwarded_allow_ips` setting trusts the proxy only.
2. Middleware: request ID, body size limit, a pre-authentication rate limit keyed by client IP, and a structured access log (redacted, no query values).
3. The auth dependency resolves the principal (user JWT or API key) through the auth role (see [security-model.md](security-model.md#database-roles-and-row-level-security)), then loads the caller's current role from `memberships` (short Redis cache, invalidated on change). The JWT carries no role.
4. Per-principal rate limit (Redis).
5. The tenant-scoped DB session sets `app.tenant_id` with `set_config(..., true)` at the start of every transaction (SQLAlchemy `after_begin` hook, bound parameters), so RLS applies even when a service commits several times. Connections are reset on return to the pool.
6. The service executes. One exception handler maps domain errors to RFC 7807 problem responses.

### Worker

The worker exists since Phase 3 step 4 (`backend/src/agentops_server/worker/`, Celery 5.7 with the Redis transport). It runs one scheduled job so far, the abandoned execution reaper.

`create_celery(settings)` in `worker/app.py` builds the app. The module attribute `app` is built on first access, so `-A agentops_server.worker.app` works and importing the module needs no settings. Without `AGENTOPS_CELERY_BROKER_URL`, the worker and beat stop at startup with `RuntimeError: AGENTOPS_CELERY_BROKER_URL is not set: the worker needs a broker`. The Celery settings:

| Setting | Value | Effect |
| - | - | - |
| `result_backend`, `task_ignore_result` | `None`, `True` | No result is stored, so no return value reaches Redis. |
| `task_serializer`, `result_serializer`, `accept_content` | `json`, `json`, `["json"]` | Pickle and every other format are refused. |
| `task_acks_late`, `task_reject_on_worker_lost` | `True`, `True` | A message is acknowledged after its task runs, and goes back to the queue when the worker process dies. |
| `worker_prefetch_multiplier` | `1` | Each worker process reserves one message at a time. |
| `broker_connection_retry_on_startup` | `True` | The worker retries the broker at startup instead of exiting. |
| `worker_hijack_root_logger` | `False` | Celery leaves the root logger to `core/logging`. |
| `timezone`, `enable_utc` | `UTC`, `True` | Schedules run in UTC. |
| `imports` | `agentops_server.worker.app` | On macOS, billiard starts pool children as fresh interpreters, and this import gives them the logging receiver and the tasks. Linux fork children inherit both anyway. |

A receiver on `signals.setup_logging` calls `configure_worker_logging`, which runs `configure_logging` and adds the `hide_task_data` filter, so Celery never installs its own handlers and every Celery record goes through the same redaction as the API. That filter lives in `worker/app.py`, so the API process never imports Celery. It keeps task arguments, results and rejected message contents out of the logs ([security-model.md](security-model.md#logging-and-audit) has the details).

The bridge, `run(coro_factory, *, llm=False)` in `worker/bridge.py`, gives each task a fresh event loop through `asyncio.run`. Inside it, the coroutine reads `get_settings()`, opens a `Database` with `NullPool`, builds the LLM registry only when `llm=True`, and passes them to the task as a frozen `Resources(settings, db, llm)`. In `finally` it closes the registry, then disposes the engines. Engines and HTTP clients bind to the loop that opened them, so nothing outlives a run. `Database` takes an optional `poolclass`, and the API keeps its pooled engines. A test runs two eager tasks back to back in one process and fails on any "different loop", unclosed, never awaited or destroyed warning. Another checks that both engines use `NullPool`, that both runs dispose their `Database`, and that the registry is built only on request and closed afterwards.

Tasks live in `worker/tasks.py`. Celery ships no types, so mypy treats it as `Any` (one override in `pyproject.toml`), and tasks are registered with the call form `shared_task(name=...)(fn)`, because strict mypy rejects an untyped decorator. The only task is `agentops.reap_abandoned_executions`. It takes no arguments and returns the number of executions it failed.

The beat schedule is in `worker/schedule.py`:

| Entry | Task | Every | Options |
| - | - | - | - |
| `reap-abandoned-executions` | `agentops.reap_abandoned_executions` | 60 s | `expires` 50 s, so a worker that was stopped never comes back to a backlog |

The abandoned execution reaper (`modules/executions/reaper.py`):
- It lists live tenants (`deleted_at IS NULL`) through the auth role, then works on each tenant in one `agentops_app` tenant session per batch, with the 5 s `lock_timeout` and the deadlock retry that ingestion uses.
- A batch selects up to 500 ids of sdk executions that are RUNNING with `last_event_at` older than now minus `AGENTOPS_SDK_STALE_TIMEOUT_MIN`, oldest first, with `FOR UPDATE SKIP LOCKED`. A row that ingestion or a completion holds is left for the next run, and the reaper never waits on it.
- One `UPDATE ... WHERE id = ANY(:ids)` repeats the tenant, origin, status and cutoff conditions as a guard, and sets `status = 'FAILED'`, `error_type = 'abandoned'`, `ended_at = last_event_at` and `duration_ms` from `started_at` to `last_event_at`, clamped to 0 to 2^31 - 1 like a completion.
- Batches repeat until one returns fewer than 500 rows, for at most 20 rounds per tenant and run. At the cap it logs `reaper_round_cap_hit`, and the rest waits for the next minute.
- A failing tenant logs `reaper_tenant_failed` with its id and the error class only, and the run goes on with the next tenant. Rounds that already committed still count. `executions_abandoned` (tenant id and count) is logged only when the count is above 0. The reaper writes no audit row, since it is a system action over possibly many rows.
- A late completion of a reaped execution follows the terminal rules below: FAILED again is a no-op, and COMPLETED gets 409 `already_terminal`.

Configuration (both settings are server side; the API does not need the broker):

| Variable | Default | Meaning |
| - | - | - |
| `AGENTOPS_CELERY_BROKER_URL` | unset | Redis broker URL, `redis://` or `rediss://` only. Required by the worker and beat. A refused value is never echoed in the error. |
| `AGENTOPS_SDK_STALE_TIMEOUT_MIN` | `30` | Minutes after the last event before the reaper fails a RUNNING sdk execution, from 1 to 1440. |

To start them, from `backend/` with the same environment as the API plus the broker URL:

```
uv run celery -A agentops_server.worker.app worker
uv run celery -A agentops_server.worker.app beat -s /path/to/writable/celerybeat-schedule
```

The worker uses Celery's default prefork pool, and its banner shows the broker with the password masked. Run a single beat process, since two would send every task twice. Without `-s`, beat writes `celerybeat-schedule` in its working directory, so a read-only root filesystem needs `-s` with a writable path. The repository ignores `celerybeat-schedule*`.

## 3. Execution and tracing model

- One execution is one trace. The client supplies `trace_id` (32 lowercase hex chars, W3C trace-context format) and the server generates the execution's `id`. The idempotency key is `(tenant_id, trace_id)`.
- Every recorded operation is a span (`span_id`, 16 hex chars, unique within its execution) with an optional `parent_span_id`, a `kind`, start/end time and status. Point-in-time events, such as a decision or a retry notice, are spans whose end equals their start.
- Span kinds are `llm_call`, `tool_call`, `agent_decision`, `retry`, `error` and `custom`. The execution itself is the root of the trace tree: spans with no parent, or whose parent is unknown, attach to it. No span of kind `execution` exists, so a trace never has zero or two roots.
- The SDK's `tool_call` / `tool_result` pair maps to one span: the call opens it and the result closes it.
- IDs and attribute names follow OpenTelemetry (W3C IDs, GenAI semantic conventions such as `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`), so an OTLP export can be added later without a data migration (stretch).

### Execution state machine

```
PENDING ──▶ RUNNING ──▶ COMPLETED
   │           ├──────▶ FAILED      (error, timeout, retries exhausted, abandoned)
   │           └──────▶ CANCELLED
   └────────────────────▶ CANCELLED
```

| Origin | From → To | Actor |
| - | - | - |
| sdk | (create) → RUNNING | `POST /executions` or `/ingest` create item; `started_at` from the client, server time otherwise |
| sdk | RUNNING → COMPLETED / FAILED | completion (`/complete` or an `/ingest` completion item) |
| sdk | RUNNING → CANCELLED | `POST /executions/{id}/cancel`, by a member (API keys are refused) |
| sdk | RUNNING → FAILED (`error_type = abandoned`) | reaper, every 60 s: `last_event_at` older than `AGENTOPS_SDK_STALE_TIMEOUT_MIN` (default 30) |
| runtime | (create) → PENDING | `POST /workflows/{id}/runs` |
| runtime | PENDING → RUNNING | worker, `UPDATE ... WHERE status = 'PENDING' RETURNING id` (exits if 0 rows, so redelivered tasks never run twice) |
| runtime | RUNNING → COMPLETED / FAILED | worker; FAILED with `error_type = deadline_exceeded` from `asyncio.timeout` or from the reaper |
| runtime | PENDING / RUNNING → CANCELLED | `POST /executions/{id}/cancel`; the runner re-reads status before each step and stops |
| any | PENDING → re-enqueued | reaper, for runtime executions still PENDING after 5 min (lost enqueue) |

The sdk rows are implemented: the API rows in Phase 2 step 9, and the reaper in Phase 3 step 4 (see [Worker](#worker)). The runtime rows and their reapers come with the runner, in Phase 3 step 5b.

Terminal states are final. Every transition to a terminal state is a conditional `UPDATE ... WHERE status IN ('PENDING', 'RUNNING')`, and the runtime start uses `WHERE status = 'PENDING'`. Repeating the same terminal transition is an idempotent no-op: a completion with the same status, or a cancel of a CANCELLED execution. A different terminal status returns 409 `already_terminal`. Late spans for a terminal execution are stored, since they happened, and they update its totals, but they never change its status.

### Ingestion semantics

The full contract is in [api-contract.md](api-contract.md#ingestion). In short:
- `/ingest` processes items in order, each in its own savepoint, and returns per-item results. Request-level errors are reserved for auth, size, envelope schema, rate limit and lock wait problems.
- The SDK repeats the idempotent execution-create item in every batch that carries that execution's spans or completion, so a lost earlier batch never orphans later spans.
- Span upserts merge start and end halves with fixed per-column rules: start fields are never overwritten and end fields are only filled. Retries, replays and end-before-start are therefore all safe.
- Every span or completion write locks the execution row (`SELECT ... FOR NO KEY UPDATE`), so writers to one execution run one after another, and each recomputes the totals over committed spans.
- Execution totals (tokens, cost) are recomputed from the execution's `llm_call` spans in the same transaction as every span batch and completion. They are never incremented.
- A batch that registers a new agent takes the tenant's agent creation lock before any execution row lock, the same order as `POST /executions`. Two batches can still meet traces and rows in a different item order. Postgres then aborts one of them (deadlock, SQLSTATE 40P01), and the server reruns that whole transaction, up to 3 attempts; a third deadlock returns 500.
- A write waits at most 5 s for a lock (`lock_timeout`, below the app role's 10 s `statement_timeout`), then answers 503 with `Retry-After: 1`, which the SDK retries.
- Redaction runs on full values before truncation and before encryption. Names, error types and object keys stay in plaintext, so a secret found in one rejects the item instead of being redacted.

### Execution runtime (server-side)

The runtime runs declarative workflows only. Phase 3 step 5a delivers the definitions: the `workflows` table, the v1 schema in `modules/runtime/definition.py` and the routes that create and read versions (see [api-contract.md](api-contract.md#runtime)). Runs, the runner, quotas and the runtime reapers arrive in step 5b.

Pydantic validates a definition once, when its version is created, and the version is then immutable:

```json
{
  "deadline_s": 120,
  "input_schema": {
    "type": "object",
    "properties": { "query": { "type": "string" } },
    "required": ["query"]
  },
  "steps": [
    { "id": "plan", "type": "llm", "provider": "mock", "model": "mock-small",
      "prompt_template": "Plan research for: $query", "timeout_s": 30,
      "retry": { "max_attempts": 3, "backoff_s": 1.0, "on": ["rate_limited", "timeout", "provider_error"] } },
    { "id": "search", "type": "tool", "tool": "mock_search", "args": { "query": "$query" }, "timeout_s": 10 },
    { "id": "check", "type": "branch",
      "if": { "path": "steps.search.output.count", "equals": 0 }, "then": "fallback", "else": "summarize" },
    { "id": "fallback", "type": "tool", "tool": "template", "args": { "text": "No result for $query" } },
    { "id": "summarize", "type": "llm", "provider": "mock", "model": "mock-small",
      "prompt_template": "Summarize: ${steps.search.output}" }
  ]
}
```

- The top level holds `deadline_s` (1 to 600, default 120), `input_schema` and `steps` (1 to 50). Every object refuses unknown fields, types are strict, and NaN and Infinity are refused.
- `input_schema` is a flat subset of JSON Schema. `type` is `object`, `properties` maps at most 32 names to a `type` of `string`, `integer`, `number` or `boolean`, and `required` lists declared names without repeats. Names match `^[a-z][a-z0-9_]{0,31}$`, and `input` and `steps` are reserved. Nested objects and arrays are not accepted.
- Step ids follow the same pattern, are unique and cannot be `input` or `steps`. A step has one of three types:
  - `llm`: `provider`, `model` (1 to 128 printable characters), `prompt_template` (1 to 16384 characters, newlines and tabs allowed), an optional `system_template` (at most 16384), `max_tokens` (1 to 32768, default 1024), an optional `temperature` (0 to 2), `timeout_s` (1 to 300, default 30) and `retry`.
  - `tool`: `tool` (`mock_search` or `template`), `args` with exactly the names that tool takes (`query` for `mock_search`, `text` for `template`), each at most 4096 characters, `timeout_s` (1 to 60, default 10) and `retry`.
  - `branch`: `if` (a `path`, and an `equals` that is a string of at most 4096 characters, an integer, a boolean or null), `then` and `else`.
- `retry` has `max_attempts` (1 to 5, default 1), `backoff_s` (0 to 30, default 1.0) and `on`, a subset of `rate_limited`, `timeout` and `provider_error` without repeats (all three by default).
- `prompt_template`, `system_template` and tool args use `string.Template` with dotted names. There is no expression language and no `eval`. `$query` or `${input.query}` reads an input property, `${steps.plan.output}` reads what an earlier step returned, and `$$` writes a literal `$`. Every path segment after the first starts with a letter or a digit, so a path cannot name a dunder attribute. Inputs are scalars, so a path under one, such as `$query.first`, is refused.
- References are resolved at creation. A template or a branch path that names an unknown input, or a step that does not come earlier in the list, gets 422. The `then` and `else` of a branch must name steps after it. Branches only jump forward, so every run terminates.
- `provider` must be in the tenant's `allowed_providers`. The OpenAI compatible provider goes through the entry `openai` whatever its system name, as in `resolve`. Whether the server holds a key for that provider is not checked at creation.
- The v1 built-in tools are `mock_search` (deterministic fixtures) and `template`. `calculator` and `json_extract` were dropped from v1 by user decision on 2026-12-19. There are no network tools.
- No field takes a URL or a credential, since unknown fields are refused. A URL written inside a prompt is accepted. Secrets are refused: every string and every key of the definition, and the keys of JSON held in a string, go through the redaction engine with the tenant's settings, and any finding gets 422 `definition_secret`.
- The raw definition is at most 65536 bytes of UTF-8 JSON, measured with jsonb spacing before parsing. The stored form is measured again in Postgres as jsonb text, because jsonb writes some numbers out at length and defaults add fields, and a CHECK on the table holds the same cap.
- The stored form is the normalised definition: defaults filled in, with `if` and `else` under their JSON names.

Step 5b adds runs on top of these definitions:
- Each step has a timeout and a retry policy (exponential backoff with jitter, on the error kinds in `on`). Each attempt is a span with its `attempt` number, with a `retry` span between attempts. `asyncio.timeout(deadline_s)` enforces the global deadline; the Celery `time_limit` (`deadline_s + 30`) is only a backstop.
- Per-tenant quotas are checked before enqueue and again inside the task: concurrent runtime executions, LLM tokens per day and estimated cost per day.
- A branch can skip steps, and a later step can still name a skipped step's output, because the check at creation only proves the step comes earlier in the list. The runner has to handle that case.

## 4. LLM monitoring and cost

### LLM providers

`modules/llm` puts every provider behind one protocol (Phase 3 step 3). Nothing calls it yet: the runtime and the `llm_judge` evaluator will, in later steps.

- The `LLMProvider` protocol has a read only `name`, the canonical `gen_ai.system` value, and `async complete(request: LLMRequest) -> LLMResponse`.
- `LLMRequest`: `model` (1 to 128 printable characters), an optional `system` prompt, `messages` (1 to 100, role `user` or `assistant`), `max_tokens` (1 to 32768, default 1024), an optional `temperature` (0 to 2) and `timeout_s` (1 to 300, default 30). Prompts must encode as UTF-8, so a lone surrogate is refused before any provider runs.
- `LLMResponse`: `provider`, `model` (1 to 128 printable characters), `text`, `input_tokens` and `output_tokens` (strict integers from 0 to 100000000), `latency_ms` (0 to 2^31 - 1) and `finish_reason` (at most 64 printable characters, or null).
- The three models are frozen and refuse unknown fields. Prompts and response text are left out of their reprs, so a logged request never carries them.

Errors carry a `kind`, which the runtime retry policy reads (the `on` list of a step), and a fixed generic message:

| Kind | Error | Raised for |
| - | - | - |
| `rate_limited` | `RateLimited` | HTTP 429. `retry_after_s` comes from `Retry-After`, in seconds or as an HTTP date, capped at 300 s, and is null when the header is missing or unreadable. |
| `timeout` | `Timeout` | HTTP 408 and 504, an httpx timeout, or the request's total deadline (`timeout_s`). |
| `invalid_request` | `InvalidRequest` | HTTP 400, 404, 413 and 422, and an unknown mock model. |
| `provider_error` | `ProviderError` | Any other status outside 2xx (401, 403, 3xx since redirects are not followed, 5xx, 529), a transport error, a body over 4 MiB, a compressed success body, a response that fails validation, and a call on a closed client. |

An error's `code` keeps the provider's `error.type` (or `error.code`) only when it is 1 to 64 lowercase letters or underscores, so no key or URL fits in it. Otherwise it is null.

Implementations:
- `MockProvider(seed)` does no I/O and never sleeps. It knows `mock-small` and `mock-large`, and any other model gets `InvalidRequest`. Text, token counts and a latency between 20 and 499 ms come from a SHA-256 of the seed and the request, so the same request always gives the same answer. A marker in a prompt raises the matching error: `[mock:rate_limited]` (with `retry_after_s` null, so tests never wait), `[mock:timeout]`, `[mock:provider_error]` and `[mock:invalid_request]`. The model is checked before the markers. The output stops at `max_tokens`, with `finish_reason` `length` when cut and `stop` otherwise.
- `OpenAICompatibleProvider` posts to `{base_url}/chat/completions` with `Authorization: Bearer`. The system prompt goes first as a `system` message. Its `name` is `AGENTOPS_OPENAI_COMPAT_SYSTEM`. The body carries `max_tokens`; newer OpenAI models expect `max_completion_tokens`, which the runtime step will check.
- `AnthropicProvider` posts to `{base_url}/v1/messages` with `x-api-key` and `anthropic-version: 2023-06-01`. The system prompt is the top level `system` field, the text joins the `text` blocks, and `finish_reason` is `stop_reason`.
- Each HTTP provider has its own httpx client, with no redirects, no proxy from the environment, TLS verification and a 4 MiB body cap. [security-model.md](security-model.md#llm-providers) lists these controls.

Configuration (server side only; a provider is configured when its key is set):

| Variable | Default | Meaning |
| - | - | - |
| `AGENTOPS_OPENAI_COMPAT_BASE_URL` | `https://api.openai.com/v1` | Base URL of the OpenAI compatible endpoint. |
| `AGENTOPS_OPENAI_COMPAT_API_KEY` | unset | Its key: printable ASCII without whitespace. |
| `AGENTOPS_OPENAI_COMPAT_SYSTEM` | `openai` | Its registry name and `gen_ai.system`. Must match `^[a-z0-9][a-z0-9._-]{0,63}$`; `mock` and `anthropic` are refused, so it cannot replace another provider. |
| `AGENTOPS_ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | Base URL of the Anthropic API. |
| `AGENTOPS_ANTHROPIC_API_KEY` | unset | Its key: printable ASCII without whitespace. |
| `AGENTOPS_LLM_MOCK_SEED` | `42` | Seed of `MockProvider`. |

Registry and resolution:
- The app lifespan calls `build_registry(settings)` at startup and stores the result on `app.state.llm_providers`. The registry always holds `mock`, holds the OpenAI compatible provider under its system name when its key is set, and holds `anthropic` when that key is set. At shutdown, `close_registry` closes the HTTP clients before Redis and the database. Each startup builds fresh clients, because a closed httpx client cannot be reopened.
- `resolve(registry, tenant_allowed_providers, name)` checks the tenant allowlist first, so a tenant cannot probe which keys the server holds. A step can name the OpenAI compatible provider by its system name (for example `groq`) or as `openai`, and both go through the allowlist entry `openai`. Any other name is checked as is. A name the allowlist lacks gets 422 `provider_not_allowed`. An unknown custom name such as `azure` can never be allowed, so it gets that code too.
- An allowed name with no configured provider gets 422 `provider_not_configured`. Both errors are validation errors, not `LLMError`, so the retry policy never sees them.

Tenants and vocabulary:
- Base URLs and credentials come only from server configuration (environment / secret store). Tenants reference providers by name. `tenants.allowed_providers` defaults to `{mock}`, and enabling an external provider is an audited owner action. Its vocabulary (`mock`, `openai`, `anthropic`) is still a code constant.
- Provider vocabulary: there is one canonical value, equal to `gen_ai.system` (`openai`, `anthropic`, `mock`, the configured OpenAI compatible system name, or the free text an SDK user reports). Agents, spans and prices all use it.

### Cost
- Cost is computed server-side at ingestion from the versioned `model_prices` table, with the price in effect on the span's date (its end, else its start, in UTC). The lookup tries an exact `(provider, model)` match first. Otherwise a price row whose model is a prefix of the span's model applies only when the rest of the name is a dated or alias suffix: `-20240806`, `-2024-08-06`, `-latest`, or the same after `@`. Anything else is an unknown model.
- The design first said "longest prefix wins". A bare prefix rule would price `gpt-4o-mini` at the `gpt-4o` rate, or a new `claude-opus-5-6` at the `claude-opus-5` rate, though they are different models with different prices. With the suffix required, at most one prefix can match a given name, so the longest prefix rule never changes the result.
- A computed price always wins, and the client's `usage.cost_usd` is then ignored. The client cost is kept only when no price applies (`cost_source = client_reported`); otherwise `cost_source = unknown_model` and `cost_usd = NULL`. Prices are seed data with an `effective_from` date and a source note, never constants in code, and the UI labels all costs as *estimated*. The full rules are in [database-schema.md](database-schema.md#cost-semantics).

## 5. Analytics

Aggregations are SQL over `executions` and `spans` through the tenant-scoped session, in `modules/analytics`. Every query also names the tenant in its conditions and joins, so RLS stays a second layer. The five routes are read only, for viewers and `read` keys; the fields are in [api-contract.md](api-contract.md#llm-monitoring-and-analytics). Definitions:
- Success rate = COMPLETED / (COMPLETED + FAILED), over terminal executions only, and null when there are none. `failure_rate` alerts use the same denominator. Execution latency (average, percentiles, histogram) counts the same COMPLETED and FAILED executions, so the p95 of overview and of latency match.
- Execution-level filters by provider/model mean "has at least one `llm_call` span with that provider/model" (`EXISTS` subquery). The executions list and analytics share this filter and the scope filters (tenant, agent, status, origin, window). LLM metrics (tokens, latency per call, cost per provider and model, error rate) filter spans directly. On the costs route, a provider or model filter also makes the total and the per agent cost sum the matching spans, so another provider's spend in the same execution is left out.
- Span-level metrics reach spans through their execution, so the window and the execution filters apply to the parent execution's `created_at`.
- The origin filter excludes `demo` by default, except in a demo tenant, where it defaults to `demo`.
- Cost totals are reported next to `unknown_cost_executions`, and per model rows next to `unknown_cost_calls`, so unknown prices never show up as $0. Only `llm_call` spans carry cost.
- Time series use `date_trunc` buckets in naive UTC, filled with zeros by `generate_series`: hour up to 2 days, day up to 90 days, week (starting on Monday) beyond, and at most 2000 buckets. Percentiles use `percentile_cont`.

Guardrails on the shared database:
- The app role has a `statement_timeout` of 10 s and an `idle_in_transaction_session_timeout` of 30 s. An analytics request runs in a single tenant transaction that first lowers `statement_timeout` to 3 s with `set_config(..., true)`, the function form of `SET LOCAL`. A cancelled statement (SQLSTATE 57014) answers 503 `analytics_timeout` with `Retry-After: 5`, and other database errors are not mapped.
- Per tenant concurrency: a Lua script increments `ao:analytics:<tenant_id>` in Redis and refuses a fifth request in flight with 429 `analytics_busy` and `Retry-After: 1`. A refused request decrements at once and leaves the 60 s expiry alone; an accepted one refreshes it and decrements when it ends. Taking and releasing the slot run to completion even when the request is cancelled. When Redis is down, the request goes through uncounted and a warning is logged.
- Per process cap: an `asyncio.Semaphore` of 8 that never waits, checked before the tenant slot, refuses with the same 429. Each analytics request holds a pooled connection, and SQLAlchemy's default pool gives 15 per process (5 + 10 overflow), so two tenants at their full 4 slots still leave 7 connections for ingestion and CRUD.
- Windows are checked before any slot is taken: at most 366 days on overview and timeseries, at most 90 days on the span-level routes until rollups exist, and nothing before 2000-01-01.
- Indexes: no migration was needed. Under the app role, EXPLAIN showed the execution queries on `executions_tenant_created`, `executions_tenant_agent_created` or `executions_tenant_status_created`, the span queries on `spans_tenant_llm_model_started` or `spans_tenant_execution_started`, and the agent joins on `agents_tenant_id_id`. A window that covers a large share of the table gets a sequential scan, as expected.

## 6. Evaluations

- Deterministic evaluators are pure functions in `domain/evaluators`: `exact_match`, `contains`, `regex_match` (Python `re` on server-defined, length-limited patterns, run with a size cap), `json_schema` (structured output validation), `execution_success`, `latency_threshold` (score 1 up to the target, then linear decay to 0 at `max_ms`) and `tool_usage` (required / forbidden tools, optional order, max calls).
- Expected values come from `params.expected` (a constant) or `params.expected_from: "metadata.<key>"`, which reads per execution from metadata the SDK sets. One suite can therefore grade executions with different inputs.
- The model-based evaluator is `llm_judge` with a rubric. It runs through the provider abstraction on redacted payloads, and only if the tenant allows that provider. Judged content is wrapped in delimited data sections, and the docs and UI state that the evaluated content can influence the judge (prompt injection). Results are stored with `kind = model_based`, the judge provider/model and the prompt version. They are shown with a distinct badge and the caveat that this is a model's opinion, not an objective measurement. A judge running on `MockProvider` is labelled "mock judge".
- A suite is a list of criteria. A run applies a suite to a set of executions and stores a `criteria_snapshot`, so later edits to the suite never change the meaning of old results. Run summaries report the deterministic and model-based weighted means separately, plus a pass rate, and never combine them. Comparisons are a diff of two runs, or a criterion over time (`/evaluations/trends`).
- Once a suite has runs, it is archived instead of deleted.

## 7. Alerts

A rule has a metric (`failure_rate`, `avg_latency_ms`, `p95_latency_ms`, `cost_usd`, `consecutive_failures`), a comparator, a threshold, a window, an optional agent scope, `min_executions` and a cooldown. Celery beat evaluates enabled rules every minute: it lists tenants through the auth role, then evaluates each tenant's rules in that tenant's own tenant-scoped transaction. The evaluation logic is a pure function over aggregated metrics. Transitions are conditional (`UPDATE alert_rules SET state = 'triggered' WHERE id = ? AND state = 'ok' RETURNING id`), and the `alert_events` row is inserted in the same transaction only when a row is returned, so overlapping runs never double-fire. v1 notifications are in-app: the alert history page and an unread badge. `notification_status` records delivery state so that webhook channels (stretch) can be added without a schema change.

## 8. Technology decisions and trade-offs

| # | Decision | Alternatives | Why / cost |
| - | - | - | - |
| T1 | Modular monolith + one worker | Microservices | One codebase, no duplicated logic, simple local stack. Cost: scaling is per process, not per module. |
| T2 | Celery + Redis; each task runs its coroutine with `asyncio.run`, building its own NullPool engine and provider clients inside the coroutine and disposing them in `finally` | arq (maintenance mode), Dramatiq, Taskiq | Celery is the requested, battle-tested option and includes beat. Cost: a sync/async bridge, contained in `worker/` and covered by a test that runs two tasks back to back in one process. Tasks take IDs only, `task_ignore_result=True`, JSON serializer, args hidden from logs. |
| T3 | PostgreSQL for traces and analytics | ClickHouse / TimescaleDB | One datastore, transactions, RLS. Cost: analytics slow down at very high span volume. Later: monthly partitioning of `spans` on the parent execution's `created_at` (copied onto the span, included in the unique key), and rollups. |
| T4 | Payloads (inputs, outputs, error messages, stack traces) encrypted at rest with per-tenant keys | Plain JSONB | Traces are assumed confidential. Cost: no SQL search inside payloads; redacted metadata and attributes remain queryable. |
| T5 | Postgres Row-Level Security in addition to service-level tenant filters | Service filters only | Defence in depth against a forgotten `WHERE tenant_id`. Cost: a per-transaction `set_config` and three DB roles. RLS does not protect against SQL injection (injected SQL can call `set_config`); parameterised queries do. |
| T6 | Synchronous ingestion write (batched upsert) | Queue first, write later | Simpler, with read-your-writes in the UI. Revisit with a queue if p95 ingestion latency exceeds 250 ms. |
| T7 | Client-supplied `trace_id`/`span_id`, server-generated row IDs, idempotent upserts | Server-assigned everything | The SDK retries safely and never blocks on a round trip; server-side IDs avoid cross-tenant collisions on primary keys. |
| T8 | `uv` for the Python env and a hash-pinned lockfile, npm for the frontend | pip-tools, poetry, pnpm | Fast and reproducible. `uv` must be installed locally (not present yet). |
| T9 | JWT access token (15 min, no role claim) + rotating opaque refresh token in an httpOnly cookie | Server sessions only | Stateless auth on the hot path. The role is read from the DB per request (cached), and revocation goes through refresh families and `token_version`. |

## 9. Technical risks

| Risk | Impact | Mitigation |
| - | - | - |
| Scope is very large | Unfinished modules presented as done | Phase gates, stretch list, automated final-flow test, README lists only validated features. |
| Redaction false negatives | Secrets persisted | Layered detection, encryption at rest, SDK-side redaction, corpus tests (incl. secrets cut at the truncation boundary). Residual risk documented. |
| RLS misconfiguration | Isolation silently bypassed | Non-owner app role, `FORCE ROW LEVEL SECURITY`, `NULLIF(current_setting(..., true), '')` predicates. Tests: no tenant set returns zero rows; two commits in one service call stay scoped; cross-tenant attempts on every resource. |
| Async SQLAlchemy inside Celery | Event-loop / pool bugs | Per-task engine and clients, back-to-back task test. |
| Price data drift | Wrong cost estimates | Versioned prices, prefix matching, "estimated" labels, unknown models flagged. |
| SDK loses events | Incomplete traces | Bounded queue, per-item results, create item repeated per batch, `flush()`, dropped counters; documented as best-effort. Abandoned executions surface as FAILED. |
| One tenant overloads shared resources | Degraded service for all | Rate limits, analytics concurrency limits, statement timeouts, runtime quotas. |
| Demo data mixed with real data | Misleading metrics | Server-set `origin`, demo only in `is_demo` tenants, default filters, banner. |
