# API contract (v1)

Base path: `/api/v1`. JSON only. Once the API is implemented, the OpenAPI document that FastAPI generates (`/api/v1/openapi.json`) is the source of truth. This file fixes the conventions and the endpoint list.

## Conventions

Two kinds of credentials authenticate requests:
- UI: `Authorization: Bearer <access JWT>` (15 min). `POST /auth/refresh` reads the httpOnly `agentops_refresh` cookie (`Secure`, `SameSite=Strict`, path `/api/v1/auth`) and requires the header `X-AgentOps-Client: web`. That header forces a CORS preflight, and CORS allows only the UI origin.
- SDK and machines: `Authorization: Bearer aok_<prefix>_<secret>` (API key). Scopes are `ingest` (write executions, spans and completions) and `read` (read endpoints). API keys cannot call the member, invitation, key, audit log and tenant administration endpoints, except `GET /tenant` with the `read` scope. A request to any `/auth` route that carries an `aok_` key as its bearer gets 403, public routes included.

The tenant always comes from the credential. No endpoint accepts `tenant_id` in a path, query or body, with two exceptions: `POST /auth/login` (optional) and `POST /auth/switch-tenant` (required). There, `tenant_id` only picks one of the caller's own memberships, and a tenant the caller is not a member of is refused. Both issue a new token pair.

The server checks authorization on every route. It reads the caller's role from `memberships` on each request (cached for a few seconds), and the JWT carries no role.

A single resource is returned as `{ "data": { ... } }`.

A list uses keyset pagination with the stable order `(sort_key, id)`:
```json
{ "data": [ ... ], "meta": { "next_cursor": "opaque-or-null", "limit": 50 } }
```
`limit` defaults to 50, max 200. The cursor is the base64 of the last row's sort values. The server validates it on input, and RLS makes it useless outside its tenant.

Errors use RFC 7807 `application/problem+json`:
```json
{ "type": "https://agentops.dev/errors/validation", "title": "Validation failed",
  "status": 422, "detail": "...", "instance": "/api/v1/agents", "request_id": "...",
  "errors": [ { "loc": ["body", "name"], "msg": "..." } ] }
```
- Validation errors never echo the submitted value (pydantic's `input`, `ctx` and `url` are stripped). For an unknown field, the location stops at its parent object, so the key the client chose is not echoed either.
- Text fields (names, emails, redaction keys, the audit log `action` filter) reject C0 and C1 control characters, line and paragraph separators and bidi overrides with 422.
- A resource from another tenant and a missing resource both return 404, never 403, so IDs cannot be probed. 403 means the resource is yours but your role or scope does not allow the action.
- 429 responses include `Retry-After`, except 429 `quota_exceeded` from `POST /workflows/{workflow_id}/runs`.
- The execution write routes (`POST /executions`, `POST /executions/{id}/events`, `POST /executions/{id}/complete` and `POST /ingest`) wait at most 5 s for a lock. Past that they answer 503 `service_unavailable` with `Retry-After: 1`, which the SDK retries.

Time filters are `from` and `to`, in ISO-8601 with a timezone. The maximum range is 366 days for execution-level queries, and 90 days for span-level analytics and for sorting by duration or cost.

Limits: the request body is at most 1 MiB (413 otherwise), an ingestion batch is at most 500 items, and any single payload field is at most 256 KiB. Larger values are redacted first and then truncated with a `"agentops.truncated": true` marker. `metadata` and `attributes` are measured in the text jsonb stores, where a float such as `1e-300` takes 302 characters in fixed point.

## Endpoints

The Access column gives the minimum role for user tokens (`viewer` < `member` < `admin` < `owner`) and, after a slash, the API key scope. An entry with no scope means API keys are refused.

### Auth
| Method | Path | Access | Notes |
| - | - | - | - |
| POST | /auth/register | public | Creates a user and a tenant, and the caller becomes owner. Returns 201 with the token response plus `user_id` and `tenant_id`. 10 per hour per IP. A taken email gets 409 `email_taken` (enumeration through register is a documented limitation, mitigated by rate limits). A weak password gets 422 `weak_password`. |
| POST | /auth/login | public | Body: `email`, `password`, optional `tenant_id`. Without `tenant_id` the oldest live membership is used. Buckets: 30/min per IP, 10 per 15 min per (email, IP), 50 per 15 min per email across IPs, no hard lockout. An unknown email, a wrong password, an inactive user and a `tenant_id` the user is not a member of all get the same 401 `invalid_credentials`, with similar timing. A user with no live membership gets 403 `no_active_tenant`. |
| POST | /auth/refresh | cookie | Requires `X-AgentOps-Client: web` (403 `csrf` otherwise). 120/min per IP. Rotates the token. Requires a live membership and an active user. Reusing a rotated token revokes the family, unless it is the immediately previous token within 30 s: that returns 409 `refresh_in_progress` and the client retries with its newest cookie. A refresh that fails with 401 clears the cookie. |
| POST | /auth/logout | user | Revokes the current refresh family. 204, clears the cookie. |
| POST | /auth/logout-all | user | Bumps `token_version` and revokes every family. 204, clears the cookie. |
| POST | /auth/switch-tenant | user | Body: `tenant_id`. The caller must be a member of the target tenant, otherwise 404. Revokes the current family and returns a new token pair. |
| POST | /auth/change-password | user | Body: `current_password`, `new_password`. 5 per 15 min per user. Bumps `token_version`, revokes every family and returns a new token pair, so the caller stays signed in. A wrong current password gets 403 `invalid_password`. |
| GET | /auth/me | user | User, active tenant, role, memberships (with tenant names). |
| POST | /invitations/accept | user | Body: `token`. 10 per 15 min per user. An unknown, revoked, expired or already accepted token, an invited email that differs from the user's email (compared case insensitively) and a deleted tenant all get the same 404 `invitation_invalid`. A user who is already a member of the tenant gets 409 `already_member`. Returns 200 with `{tenant_id, role}`, and the user then calls `/auth/switch-tenant` to work in that tenant. |

Login, refresh, switch-tenant and change-password return `{"data": {"access_token": "...", "token_type": "bearer", "expires_in": 900}}` and set the refresh cookie: `agentops_refresh`, `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/api/v1/auth`, `Max-Age` 14 days. When password hashing is saturated, the login, register and change-password routes answer 503 with `Retry-After`. When Redis is down, the auth buckets answer 503 `rate_limiter_unavailable`.

### Tenant administration
| Method | Path | Access |
| - | - | - |
| GET | /tenant | viewer / read. Returns `id`, `name`, `slug`, `is_demo`, `retention_days`, `redaction_config`, `allowed_providers`, `quotas` and `created_at`. |
| PATCH | /tenant | admin. Fields: `name`, `retention_days` (1 to 3650), `redaction_config` (`denied_keys` and `allowed_keys`: up to 100 names of 1 to 64 printable characters each; `redact_emails` and `redact_phones`: booleans), `allowed_providers` (a subset of `mock`, `openai` and `anthropic`, with no repeats), `quotas` (`max_concurrent_runs` 1 to 1000, `max_tokens_per_day` 1 to 10^12, `max_cost_usd_per_day` above 0 and at most 1000000 with at most 6 decimals, returned as a string). Changing `allowed_providers` or `quotas` needs owner: an admin gets 403 and nothing is applied. Types are strict, so `true` or `"5"` for an integer and `"yes"` for a boolean get 422, and so do unknown fields and null values. `redaction_config` and `quotas` replace the stored object as a whole. Returns 200 with the tenant. Only the fields whose value changes are written and audited, so a PATCH that changes nothing writes no audit row. |
| DELETE | /tenant | owner. Body: `slug`, which must equal the tenant's slug (422 `slug_mismatch` otherwise). Sets `deleted_at`, revokes every refresh token of the tenant and returns 202 with no body. Every credential of the tenant then gets 401. The purge job and crypto-shredding come later with the worker. |
| GET | /tenant/members | admin. Keyset pagination. Each item has `user_id`, `email`, `display_name`, `role` and `created_at`. |
| PATCH | /tenant/members/{user_id} | admin. Body: `role`. The target's current role and the new role must both be ≤ the caller's role (403 otherwise), so only owners change or remove an owner row or grant owner. The last owner cannot be demoted (409 `last_owner`). An unknown user or a user of another tenant gets 404. Demoting a member revokes their pending invitations whose role is above the new role. Returns 200 with the member item. |
| DELETE | /tenant/members/{user_id} | admin, same rules. The last owner cannot be removed (409 `last_owner`). Deletes the membership, sets `creator_removed_at` on the API keys the member created in this tenant, revokes their pending invitations and their refresh tokens for this tenant. Returns 204. |
| POST | /tenant/transfer-ownership | owner. Body: `user_id`, which must be another member of the tenant (404 otherwise, 422 for the caller). In one transaction the target becomes owner and the caller becomes admin. Returns 204. |
| POST | /invitations | admin. Body: `email`, `role` (`admin`, `member` or `viewer`, so at most an admin caller's own role; `owner` gets 422). An email that is already a member of this tenant gets 409 `already_member`. Inviting an email again revokes its pending invitation, and a concurrent invitation of the same email gets 409 `invitation_pending`. Returns 202 with `{id, email, role, expires_at, token}`, with the same shape whether or not the email has an account. The token is shown once and is shared out of band (no email delivery in v1). 100 per hour per tenant. |
| GET | /invitations | admin. Keyset pagination ordered by `created_at` then `id`, descending. Each item has `id`, `email`, `role`, `invited_by`, `created_at`, `expires_at` and `status` (`pending`, `accepted`, `revoked` or `expired`), never the token hash. |
| DELETE | /invitations/{id} | admin. Revokes the invitation and returns 204. Idempotent. An accepted invitation gets 409 `invitation_accepted`, and another tenant's invitation gets 404. |
| GET | /api-keys | admin. Keyset pagination ordered by `created_at` then `id`, descending. An invalid cursor gets 422. Each key shows `creator_removed_at`, set when its creator is removed from the tenant. |
| POST | /api-keys | admin. Body: `name` (1 to 100 characters), `scopes` (a non empty subset of `ingest` and `read`), optional `expires_at` in the future. Returns 201 with the full key, shown once. |
| DELETE | /api-keys/{id} | admin. Revokes the key and returns 204. Idempotent. Another tenant's key gets 404. |
| GET | /audit-logs | admin. The tenant's rows only (RLS). Keyset pagination ordered by `created_at` then `id`, descending. Optional `action` filter (exact match). Each item has `id`, `action`, `actor_user_id`, `actor_api_key_id`, `target_type`, `target_id`, `ip`, `user_agent`, `details` and `created_at`. |

When Redis is down, the invitation creation and accept buckets answer 503 `rate_limiter_unavailable`.

### Agents
| Method | Path | Access |
| - | - | - |
| POST | /agents | member. Body: `name` (1 to 100 characters), optional `description` (at most 2000 characters, newlines and tabs allowed), `provider`, `model` (1 to 128 printable characters) and `config` (a JSON object, `{}` by default). Creates the agent with `source = ui` and `status = active` and returns 201 with the item. A name already used in the tenant gets 409 `agent_name_taken`. A tenant holds at most 1000 agents, so a new agent past that gets 409 `agent_limit`. |
| GET | /agents | viewer / read. Keyset pagination ordered by `created_at` then `id`, descending. Filters: `status`, `provider`, `source`, `q` (a literal, case sensitive name prefix, so `%` and `_` match only themselves). Each item has `id`, `name`, `description`, `source`, `provider`, `model`, `status`, `config`, `created_at` and `updated_at`. |
| GET | /agents/{agent_id} | viewer / read. Returns the item with a `stats` object. An unknown agent or another tenant's agent gets 404. |
| PATCH | /agents/{agent_id} | member. Fields: `name`, `description`, `provider`, `model`, `config`. A null `description`, `provider` or `model` clears it, while `name` and `config` cannot be null. `status` and `source` cannot be patched, and unknown fields get 422. `config` replaces the stored object as a whole. Values are compared as jsonb stores them, so `true`, `1` and `1.0` count as changes, and a number that jsonb rewrites (`1e20`, `-0.0`) does not. Only the fields whose value changes are written and audited, so a PATCH that changes nothing writes nothing. A name already used gets 409 `agent_name_taken`. Returns 200 with the item. |
| POST | /agents/{agent_id}/activate, /deactivate | member. Idempotent: an agent already in that status is returned as is, with no audit row. Returns 200 with the item. |

Every mutation above answers 403 to an API key, whatever its scopes. A key with the `ingest` scope creates an agent in one way only: SDK auto-registration, when `POST /executions` or an `/ingest` execution item names an unknown `agent_name`. The agent then gets `source = sdk`, counts toward the 1000 agent cap (`agent_limit`), and writes an `agent.created` audit row with the key as actor. A key never changes an existing agent.

`provider` is descriptive. It is stripped, lowercased and must match `^[a-z0-9][a-z0-9._-]{0,63}$`. It is not checked against the tenant's `allowed_providers`, which govern the server side LLM calls of Phase 3.

`config` is a JSON object of at most 16 KiB (compact UTF-8 JSON) with a nesting depth of at most 8. Keys are 1 to 64 printable characters, strings must not contain NUL, and NaN and Infinity are refused (422). A key or string that contains `://` or starts with `www.` gets 422 `config_url`. When the redaction engine, run with the tenant's `redaction_config`, finds anything in a key or a value, the request gets 422 `config_secret`. Strings that hold JSON (an object, an array or a string literal) are decoded and checked the same way, so an escaped URL or secret is caught. JSON inside a string must not repeat a key (422), because a repeated key would hide an earlier value from the checks. Errors never echo the rejected value.

`stats` is computed from the agent's executions on each read, and the list does not include it:
- `executions`: the number of executions.
- `success_rate`: COMPLETED divided by COMPLETED + FAILED, or null when none has completed or failed. A cancel comes from a user, so it does not count.
- `last_execution_at`: the latest `created_at`, or null.
- `p50_duration_ms`: the median `duration_ms` of the COMPLETED and FAILED executions, or null when there are none.
- `total_cost_usd`: the sum of the executions' `cost_usd`, so known costs only (see [cost semantics](database-schema.md#cost-semantics)), and 0 when there is none.

### Executions and traces
| Method | Path | Access | Notes |
| - | - | - | - |
| POST | /executions | member / ingest | Body: `trace_id?` (32 lowercase hex characters; the server generates one when it is missing), exactly one of `agent_id` and `agent_name`, `name?` (1 to 100 printable characters), `input?`, `metadata?` (a JSON object), `started_at?` (server time by default). Creates the execution in RUNNING with `origin = sdk` and returns 201 with the summary. Replaying a known `trace_id` returns 200 with the existing row and changes nothing. An unknown `agent_name` auto-registers an agent (`source = sdk`), and at 1000 agents a new name gets 409 `agent_limit`. An unknown `agent_id` gets 404. An inactive agent gets 409 `agent_inactive`, for new executions only. A secret in `name`, `agent_name` or a `metadata` key gets 422. |
| GET | /executions | viewer / read | Keyset pagination, `limit` 1 to 200 (default 50). Filters: `agent_id`, `status`, `origin`, `provider` and `model` (the execution has a matching `llm_call` span), `from` and `to` on `created_at` (`to` after `from`, at most 366 days apart), `min_duration_ms`, `has_error` (`true` means FAILED, `false` any other status), `metadata` (a JSON object of at most 2000 characters, matched by jsonb containment; NUL, NaN and lone surrogates get 422), `q` (a literal, case sensitive name prefix of 1 to 100 printable characters). Sort: `created_at` (default), `duration_ms` or `cost_usd`, always descending. The last two put nulls last and need `from` and `to` at most 90 days apart. Unknown parameters and invalid cursors get 422. Items are summaries without payloads. |
| GET | /executions/{id} | viewer / read | The summary plus the decrypted `input`, `output` and `error_message`. |
| GET | /executions/{id}/events | viewer / read | Spans ordered by start time then `id`, with their `attributes` and decrypted `input`, `output`, `error_message` and `stack_trace`. Keyset pagination with `limit` 1 to 20 (default 20), so one page holds a bounded amount of payload. |
| GET | /executions/{id}/trace | viewer / read | The whole tree in one response, without payloads or attributes: `execution_id`, `trace_id`, `status`, `totals` per span kind (`count`, `input_tokens`, `output_tokens`, `cost_usd`) and `spans`, each with its `children`. A span whose parent is unknown attaches to the execution, a parent cycle is cut at its earliest span, and spans deeper than 64 levels become siblings of their parent. |
| POST | /executions/{id}/events | member / ingest | Body: `items`, at most 500 span events, with the per item results of `/ingest`. `type` and `trace_id` are optional here, and a `trace_id` that differs from the execution's gets `validation`. An unknown execution gets 404 for the whole request. |
| POST | /executions/{id}/complete | member / ingest | Body: `status` (`COMPLETED` or `FAILED`), `output?`, `error?` (`type` of 1 to 128 printable characters, `message?`), `ended_at?` (server time by default). Returns 200 with the summary. The same terminal status again is a no-op (200), and any other status gets 409 `already_terminal`. An execution whose origin is not `sdk` gets 422, and so does a secret in `error.type`. |
| POST | /executions/{id}/cancel | member | Users only. A PENDING or RUNNING execution of any origin becomes CANCELLED, with `ended_at` set to server time. An execution already CANCELLED is returned as is (200), and another terminal status gets 409 `already_terminal`. |
| DELETE | /executions/{id} | admin | Deletes the execution and its spans, writes an `execution.deleted` audit row with the `trace_id`, and returns 204. A runtime execution that is PENDING or RUNNING, or that ended since 00:00 UTC today, gets 409 `counted_in_quota`, because it counts toward today's runtime quotas. An unknown execution gets 404. |
| POST | /ingest | member / ingest | SDK batch endpoint. See below. |

The summary of an execution has `id`, `agent_id`, `workflow_id`, `trace_id`, `origin`, `name`, `status`, `metadata`, `started_at`, `ended_at`, `last_event_at`, `duration_ms`, `input_tokens`, `output_tokens`, `total_tokens`, `cost_usd`, `cost_complete`, `span_count`, `error_type` and `created_at`.

A `trace_id` is not a secret, so a write must not let a key read an execution. An API key without the `read` scope therefore gets only `id`, `trace_id` and `status` when `POST /executions` replays a known trace (200) and from `/complete`. The 201 of a creation returns the full summary of what the caller just sent.

A deadlock between two writers reruns the whole transaction, up to 3 attempts.

### Runtime
| Method | Path | Access |
| - | - | - |
| POST | /agents/{agent_id}/workflows | member. Body: `name` (1 to 100 printable characters, stripped) and `definition` (the v1 schema, see [architecture.md](architecture.md#execution-runtime-server-side)). Unknown fields get 422. Creates the next version of that name for the agent, starting at 1. Returns 201 with `id`, `agent_id`, `name`, `version`, `definition` (the stored form, defaults included), `created_by` and `created_at`. An unknown agent or another tenant's agent gets 404. A tenant holds at most 10000 workflow versions, so a create past that gets 409 `workflow_limit`. |
| GET | /agents/{agent_id}/workflows | viewer / read. Keyset pagination ordered by `created_at` then `id`, descending, so the newest version comes first. Optional `name` filter (exact match). Each item has `id`, `agent_id`, `name`, `version`, `created_by` and `created_at`, without the definition. An unknown agent or another tenant's agent gets 404. |
| GET | /workflows/{workflow_id} | viewer / read. Returns the item with its `definition`. An unknown workflow or another tenant's workflow gets 404. |
| POST | /workflows/{workflow_id}/runs | member. Body: `input`, a JSON object checked against the workflow's `input_schema` (`{}` by default, and the body may be left out). Unknown fields get 422. Checks the quotas, creates a runtime execution in PENDING, commits it, then enqueues it. Returns 202 with the execution summary (`id`, `status` `PENDING`, `workflow_id`, `created_at` and the other summary fields). An unknown workflow or another tenant's workflow gets 404. The other errors are listed below. |

The create and run routes answer 403 to an API key, whatever its scopes. No route changes or deletes a version, so a change is a new version. A create writes a `workflow.created` audit row with the agent id and the name in the details, never the definition.

Versions of one name are numbered under a per tenant lock, so two concurrent creates get 1 and 2 instead of a 500. In an agent's list, newest first matches version order: a new version's `created_at` is at least 1 µs after the agent's newest one, so it can carry microseconds (for example `...39.000001Z`).

A rejected definition gets one of these errors, and none echoes the submitted value:
- `validation` (422): schema errors, a definition over 65536 bytes (measured on the raw JSON and again on the stored jsonb text), and reference or branch errors, whose message gives the path, for example `steps[1].then: must name a step after the branch`. A bad step `type` gets the fixed message `type must be llm, tool or branch`. A bad `input_schema.properties` map or tool `args` map gets one fixed error that names no key, so thousands of bad entries still give one error.
- `provider_not_allowed` (422): an `llm` step names a provider outside the tenant's `allowed_providers`. `detail` names the step id.
- `definition_secret` (422): the redaction engine, run with the tenant's `redaction_config`, found something in a string, in a key or in the keys of JSON held in a string. `detail` gives the field path, for example `steps[0].prompt_template contains a secret`, and a key is reported under the path of its parent.

A run request gets one of these errors, and none echoes the input:
- `validation` (422): `input.<name>: required`, `input.<name>: must be ...` (for example `must be a string of at most 16384 characters` or `must be an integer`), `input: unknown property`, which does not quote the name, and `input must be at most 262144 bytes as JSON` when redaction would have to truncate the input.
- `quota_exceeded` (429): `detail` is `concurrent_runs`, `tokens_per_day` or `cost_usd_per_day`, the first quota used up (see [architecture.md](architecture.md#quotas)). This 429 carries no `Retry-After`.
- `runtime_unavailable` (503): the server has no `AGENTOPS_CELERY_BROKER_URL`, so it cannot enqueue runs.

A 202 means the row is committed. If the enqueue itself fails, the route still answers 202, and the runtime reaper sends the run again after 5 minutes. The run then goes on in the worker: `GET /executions/{id}` gives its status, output and error, `/events` and `/trace` its spans, and `POST /executions/{id}/cancel` stops it. A failed run has an `error_type` from the list in [architecture.md](architecture.md#error-types).

### LLM monitoring and analytics
| Method | Path | Access | Notes |
| - | - | - | - |
| GET | /analytics/overview | viewer / read | Execution level, window of at most 366 days. Totals, statuses, success rate, latency, tokens, cost, most active agents and errors by `error_type`. |
| GET | /analytics/timeseries | viewer / read | Execution level, window of at most 366 days. Executions, failures, cost and tokens per bucket. Also takes `bucket`. |
| GET | /analytics/costs | viewer / read | Span level, window of at most 90 days. Cost by agent, provider and model, and the share of unknown prices. |
| GET | /analytics/latency | viewer / read | Span level, window of at most 90 days. Histogram and percentiles of executions, and percentiles per span kind. |
| GET | /analytics/llm | viewer / read | Span level, window of at most 90 days. Per provider and model: calls, errors, tokens, latency and cost. |

Every route takes the filters `from`, `to`, `agent_id`, `provider`, `model`, `status` and `origin`. Unknown parameters and invalid values get 422, and the error never echoes the value.
- `from` and `to` apply to the execution's `created_at`, with `from` included and `to` excluded. Without `to` the window ends now, and without `from` it starts 7 days before `to`, so a `from` in the future with no `to` gets 422. `to` must be after `from`, neither may be before `2000-01-01T00:00:00Z`, and the window is capped at 366 days on overview and timeseries and at 90 days on costs, latency and llm. These checks run before a concurrency slot is taken.
- `provider` follows the agent rule (stripped, lowercased, `^[a-z0-9][a-z0-9._-]{0,63}$`) and `model` is 1 to 128 printable characters. `status` is one of the five execution statuses, and `origin` is `sdk`, `runtime` or `demo`.
- Without `origin`, a normal tenant sees everything except `demo`, and a demo tenant sees only `demo`. An explicit `origin` replaces that default.
- At execution level, `provider` and `model` keep the executions that have at least one matching `llm_call` span. Span level numbers read spans through their execution, so the window and the execution filters apply to the parent execution, and with `provider` or `model` only the matching `llm_call` spans remain.
- Another tenant's `agent_id` gives empty results with 200, never 404.

Responses are wrapped in `{"data": ...}`. Money is a string with 6 decimals, `"0.000000"` when there is none. Averages and percentiles are floats in milliseconds, null when no row qualifies. Rates are floats from 0 to 1, and counts and tokens are integers.

`/analytics/overview` returns:
- `executions`, and `by_status` with a count for each of `PENDING`, `RUNNING`, `COMPLETED`, `FAILED` and `CANCELLED`.
- `success_rate`: COMPLETED / (COMPLETED + FAILED), null when there are neither.
- `avg_duration_ms` and `p95_duration_ms`, over the COMPLETED and FAILED executions that have a duration.
- `input_tokens`, `output_tokens`, `total_tokens`, `cost_usd` (the sum of the executions' known costs) and `unknown_cost_executions` (executions with `cost_complete = false`).
- `top_agents`: at most 5 `{agent_id, name, executions}`, most executions first, then by `agent_id`.
- `errors`: at most 10 `{error_type, count}` over FAILED executions, most frequent first, then by `error_type`.

`/analytics/timeseries` returns a list of `{bucket_start, executions, failed, cost_usd, unknown_cost_executions, total_tokens}`, oldest first.
- `bucket` is `hour`, `day` or `week`. The default is `hour` for a window of at most 2 days, `day` up to 90 days and `week` beyond.
- Buckets are cut in UTC, so a daylight saving change never shifts them, and a week starts on Monday. The buckets at both ends stay in the list even when the window covers only part of them, and a bucket with no execution comes back with zeros.
- A window that holds more than 2000 buckets gets 422.

`/analytics/costs` returns:
- `cost_usd` and `unknown_cost_executions`.
- `by_agent`: at most 50 `{agent_id, name, cost_usd, executions}`.
- `by_provider`: one `{provider, cost_usd, calls}` per provider, with no cap.
- `by_model`: at most 50 `{provider, model, cost_usd, calls, unknown_cost_calls}`. `unknown_cost_calls` counts the spans with no cost, including `llm_call` spans that have only started.
- `unknown_price_share`: `llm_call` spans with `cost_source = unknown_model` divided by the spans that have a `cost_source`, null when there are none.
- The three lists are sorted by cost, highest first, then by their keys (`by_model` puts the most calls first, before its keys). Only `llm_call` spans carry cost, so a cost on another span kind never counts.
- Without `provider` and `model`, `cost_usd` and `by_agent` sum the executions' costs. With either filter, they sum the cost of the matching `llm_call` spans only, like `by_provider` and `by_model`, and `by_agent[].executions` counts the executions that have a matching span. Overview and timeseries stay at execution level, so with the same filter their cost also includes what other providers cost in those executions, and it can be higher than the costs route's.

`/analytics/latency` returns:
- `executions`: a `histogram` list of `{le, count}` and `p50`, `p90`, `p95` and `p99`, over the COMPLETED and FAILED executions that have a duration, the same set as overview's `p95_duration_ms`. `le` takes the values 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000 and 300000, then null for anything above 300000. Each count covers the band from the previous bound (excluded) to `le` (included), so the counts are not cumulative. A `status` filter of `PENDING`, `RUNNING` or `CANCELLED` gives all counts at zero and null percentiles.
- `by_span_kind`: one `{kind, count, p50, p95, p99}` per span kind, over spans that have a duration, sorted by kind. With `provider` or `model`, only `llm_call` remains.

`/analytics/llm` returns at most 100 `{provider, model, calls, errors, error_rate, input_tokens, output_tokens, total_tokens, avg_latency_ms, p95_latency_ms, cost_usd, unknown_cost_calls}` over `llm_call` spans, most calls first, then by provider and model. `errors` counts spans with status `error`, `error_rate` is `errors / calls`, and `total_tokens` is input plus output.

Analytics has two error codes of its own:
- 503 `analytics_timeout` with `Retry-After: 5`, when a query runs past 3 s.
- 429 `analytics_busy` with `Retry-After: 1`, when 4 analytics requests of the tenant are already in flight, or 8 in the same API process. When Redis is down the tenant limit lets requests through, and the process limit still applies.

### Model prices
| Method | Path | Access | Notes |
| - | - | - | - |
| GET | /model-prices | viewer / read | The price table, global reference data that every tenant reads the same way. Read only: no route writes it. Keyset pagination ordered by `provider`, `model`, then `effective_from` descending, `limit` 1 to 200 (default 50). The cursor holds those three values and accepts up to 2048 characters, because it carries a model name. Filters: `provider` (stripped, lowercased and checked against `^[a-z0-9][a-z0-9._-]{0,63}$`) and `model` (exact match, 1 to 128 printable characters). Each item has `id`, `provider`, `model`, `input_usd_per_mtok`, `output_usd_per_mtok` (USD per million tokens, strings with 6 decimals), `effective_from` and `source_note`. An invalid cursor or filter gets 422, and a key with only the `ingest` scope gets 403. |

### Evaluations
| Method | Path | Access |
| - | - | - |
| POST / GET | /evaluation-suites | member / viewer |
| GET / PATCH | /evaluation-suites/{id} | viewer / member |
| DELETE | /evaluation-suites/{id} | member. Archives the suite if it has runs, and deletes it otherwise. |
| POST | /evaluation-suites/{id}/runs | member. Body: execution filter. Returns 202. |
| GET | /evaluations | viewer. Run history. |
| GET | /evaluations/{run_id} | viewer. Results and summary. |
| GET | /evaluations/compare?run_a=&run_b= | viewer. Per-criterion and per-execution diff. |
| GET | /evaluations/trends?suite_id=&criterion_key=&from=&to= | viewer. One criterion over time. |

### Alerts
| Method | Path | Access |
| - | - | - |
| POST / GET | /alert-rules | admin / viewer |
| PATCH / DELETE | /alert-rules/{id} | admin |
| GET | /alerts | viewer. Alert event history with notification status. |
| POST | /alerts/{id}/read | viewer |

### Health
| Method | Path | Access |
| - | - | - |
| GET | /healthz, /readyz | public, returns no data |

An operator creates the demo environment with a CLI command, not an HTTP endpoint (see [roadmap](roadmap.md)).

## Ingestion

`POST /api/v1/ingest` (scope `ingest`):

```json
{
  "items": [
    { "type": "execution", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "agent_name": "research-agent", "name": "nightly-run", "started_at": "2026-12-03T10:15:00Z",
      "input": {}, "metadata": { "environment": "dev" } },
    { "type": "span", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "span_id": "a1b2c3d4e5f60718", "parent_span_id": null,
      "kind": "llm_call", "name": "research_request",
      "phase": "start | end | point | complete",
      "start_time": "2026-12-03T10:15:00.123Z", "end_time": "2026-12-03T10:15:01.433Z",
      "status": "ok | error | unset", "attempt": 1,
      "input": {}, "output": {},
      "attributes": { "gen_ai.system": "anthropic", "gen_ai.request.model": "..." },
      "usage": { "input_tokens": 120, "output_tokens": 480, "cost_usd": null },
      "error": { "type": "TimeoutError", "message": "...", "stack": "..." } },
    { "type": "completion", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "status": "COMPLETED", "ended_at": "2026-12-03T10:15:09Z", "output": {}, "error": null }
  ]
}
```

- The response is 200: `{ "accepted": 3, "rejected": [ { "index": 1, "code": "validation | unknown_execution | agent_inactive | already_terminal | too_large | agent_limit", "detail": "..." } ] }`. Request-level errors are reserved for authentication (401/403), body size (413), envelope schema (422: `items` missing, or more than 500 items), rate limiting (429) and a lock wait past 5 s (503).
- Rejection codes: `validation` covers schema errors, an unknown `agent_id`, a secret in a name, key or error type, NUL in metadata or attributes, a span or completion for a `runtime` or `demo` execution, and a span that switches its kind to or from `llm_call`. `unknown_execution`: no execution has this `trace_id`. `agent_inactive` and `already_terminal` mean the same as on the HTTP routes. `too_large`: the execution already holds 10000 spans and the item would add a new one. `agent_limit`: the item would register an agent past the 1000 agent cap. For a schema error, `detail` gives the field path and the error type, never the submitted value.
- Every item needs `type` (`execution`, `span` or `completion`) and `trace_id`. Items are processed in order, each in its own savepoint: an item is atomic, but the batch is not. An `execution` item has the body of `POST /executions` and is idempotent on `trace_id`: a known `trace_id` changes nothing. `span` and `completion` items reference their execution by `trace_id` and are rejected with `unknown_execution` if none exists, so the SDK repeats the `execution` item in every batch that carries that trace. A `completion` item has the body of `/complete`.
- `phase`: `start` needs `start_time`, `end` needs `end_time`, `point` uses `start_time` for both, and `complete` carries both (`end_time` not before `start_time`), for operations that have already finished, such as `trace.llm_call(latency_ms=...)`. Every phase must include `kind` and `name`. A `start` event brings its `start_time`, `parent_span_id`, `attempt`, `input` and `attributes`; its `end_time`, `status`, `output`, `usage` and `error` are ignored. `attempt` is 1 to 32767. Token counts are integers from 0 to 100000000, and `cost_usd` is a number from 0 to 1000000 with at most 6 decimals. The merge rules are in [database-schema.md](database-schema.md#span-merge-rules).
- For `llm_call` spans, the server computes the cost from `model_prices` when a price applies, and then ignores `usage.cost_usd`. The client cost is stored only when no price applies (`cost_source = client_reported`). The lookup rules are in [database-schema.md](database-schema.md#cost-semantics).
- `origin` is not accepted; the server sets `sdk`. Spans and completions sent to a `runtime` or `demo` execution are rejected (`validation`).
- The server processes each value in this order: validate, refuse secrets in plaintext names, keys and error types, redact (full value), truncate, encrypt, write. Redaction covers `input`, `output`, `metadata`, `attributes`, `error.message` and `error.stack`. Attribute keys that start with `agentops.` are dropped, because only the server writes them: `agentops.redactions` (counts per class), `agentops.start_missing` and `agentops.truncated`.
- A batch that registers a new agent name takes the tenant's agent creation lock before it locks any execution, so batches that register agents for one tenant run one after another.
- After each batch, the server recomputes the totals of every touched execution in the same transaction and updates `last_event_at`.
