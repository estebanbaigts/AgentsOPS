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
- Validation errors never echo the submitted value (pydantic's `input`, `ctx` and `url` are stripped).
- Text fields (names, emails, redaction keys, the audit log `action` filter) reject C0 and C1 control characters, line and paragraph separators and bidi overrides with 422.
- A resource from another tenant and a missing resource both return 404, never 403, so IDs cannot be probed. 403 means the resource is yours but your role or scope does not allow the action.
- 429 responses include `Retry-After`.

Time filters are `from` and `to`, in ISO-8601 with a timezone. The maximum range is 366 days for execution-level queries, and 90 days for span-level analytics and for sorting by duration or cost.

Limits: the request body is at most 1 MiB (413 otherwise), an ingestion batch is at most 500 items, and any single payload field is at most 256 KiB. Larger values are redacted first and then truncated with a `"agentops.truncated": true` marker.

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
| POST | /agents | member. Body: `name` (1 to 100 characters), optional `description` (at most 2000 characters, newlines and tabs allowed), `provider`, `model` (1 to 128 printable characters) and `config` (a JSON object, `{}` by default). Creates the agent with `source = ui` and `status = active` and returns 201 with the item. A name already used in the tenant gets 409 `agent_name_taken`. |
| GET | /agents | viewer / read. Keyset pagination ordered by `created_at` then `id`, descending. Filters: `status`, `provider`, `source`, `q` (a literal, case sensitive name prefix, so `%` and `_` match only themselves). Each item has `id`, `name`, `description`, `source`, `provider`, `model`, `status`, `config`, `created_at` and `updated_at`. |
| GET | /agents/{agent_id} | viewer / read. Returns the item. An unknown agent or another tenant's agent gets 404. |
| PATCH | /agents/{agent_id} | member. Fields: `name`, `description`, `provider`, `model`, `config`. A null `description`, `provider` or `model` clears it, while `name` and `config` cannot be null. `status` and `source` cannot be patched, and unknown fields get 422. `config` replaces the stored object as a whole. Values are compared as jsonb stores them, so `true`, `1` and `1.0` count as changes, and a number that jsonb rewrites (`1e20`, `-0.0`) does not. Only the fields whose value changes are written and audited, so a PATCH that changes nothing writes nothing. A name already used gets 409 `agent_name_taken`. Returns 200 with the item. |
| POST | /agents/{agent_id}/activate, /deactivate | member. Idempotent: an agent already in that status is returned as is, with no audit row. Returns 200 with the item. |

API keys cannot create or change agents: every mutation above answers 403 to an API key, whatever its scopes.

`provider` is descriptive. It is stripped, lowercased and must match `^[a-z0-9][a-z0-9._-]{0,63}$`. It is not checked against the tenant's `allowed_providers`, which govern the server side LLM calls of Phase 3.

`config` is a JSON object of at most 16 KiB (compact UTF-8 JSON) with a nesting depth of at most 8. Keys are 1 to 64 printable characters, strings must not contain NUL, and NaN and Infinity are refused (422). A key or string that contains `://` or starts with `www.` gets 422 `config_url`. When the redaction engine, run with the tenant's `redaction_config`, finds anything in a key or a value, the request gets 422 `config_secret`. Strings that hold JSON (an object, an array or a string literal) are decoded and checked the same way, so an escaped URL or secret is caught. JSON inside a string must not repeat a key (422), because a repeated key would hide an earlier value from the checks. Errors never echo the rejected value.

Computed statistics (executions, success rate, last execution, latency, cost) are not returned yet. They arrive with the executions step, because the `executions` table does not exist yet.

### Executions and traces
| Method | Path | Access | Notes |
| - | - | - | - |
| POST | /executions | member / ingest | Create. Body: `trace_id`, `agent_name` or `agent_id`, `name?`, `input?`, `metadata?`, `started_at?`. Creates the execution in RUNNING with `origin = sdk`. Replaying the same `trace_id` returns 200 with the existing row. An unknown `agent_name` auto-registers an agent (`source = sdk`). An inactive agent returns 409 `agent_inactive`, for new executions only. |
| GET | /executions | viewer / read | Filters: `agent_id`, `status`, `origin`, `provider`, `model` (the execution has a matching `llm_call` span), `from`, `to`, `min_duration_ms`, `has_error` (= FAILED), `metadata` (JSON containment), `q` (name prefix). Sort: `created_at` (default), `duration_ms`, `cost_usd`. |
| GET | /executions/{id} | viewer / read | Includes the decrypted input and output. |
| GET | /executions/{id}/events | viewer / read | Spans as a flat list, ordered by start time. |
| GET | /executions/{id}/trace | viewer / read | Span tree rooted at the execution, with per-kind totals. |
| POST | /executions/{id}/events | member / ingest | Batch of span events, with the same per-item semantics as `/ingest`. |
| POST | /executions/{id}/complete | member / ingest | `status ∈ {COMPLETED, FAILED, CANCELLED}`, plus output or error. Sending the same terminal status again returns 200 (no-op), and a different one returns 409 `already_terminal`. |
| POST | /executions/{id}/cancel | member | UI and runtime path. |
| DELETE | /executions/{id} | admin | Audited. |
| POST | /ingest | ingest | SDK batch endpoint. See below. |

### Runtime
| Method | Path | Access |
| - | - | - |
| POST / GET | /agents/{agent_id}/workflows | member / viewer. POST creates a new immutable version. |
| GET | /workflows/{id} | viewer |
| POST | /workflows/{id}/runs | member. Quota check, then 202 with the execution id (PENDING, enqueued after commit). |

### LLM monitoring and analytics
All of these accept the common filters `from`, `to`, `agent_id`, `provider`, `model`, `status`, `origin`.
| Method | Path | Returns |
| - | - | - |
| GET | /analytics/overview | totals, success rate (terminal only), avg/p95 latency, tokens, cost + `unknown_cost_executions`, most active agents, error distribution by `error_type` |
| GET | /analytics/timeseries | executions, failures, cost, tokens per bucket |
| GET | /analytics/costs | cost by agent / provider / model, unknown-price share |
| GET | /analytics/latency | histogram and percentiles, overall and by span kind |
| GET | /analytics/llm | per provider/model: calls, error rate, input/output/total tokens, latency, cost |
| GET | /model-prices | price table (read-only) |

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

- The response is 200: `{ "accepted": 3, "rejected": [ { "index": 1, "code": "validation | unknown_execution | agent_inactive | already_terminal | too_large", "detail": "..." } ] }`. Request-level errors are reserved for authentication (401/403), body size (413), envelope schema (422) and rate limiting (429).
- Items are processed in order. Each item is atomic, but the batch is not. An `execution` item is an idempotent upsert keyed by `trace_id`. `span` and `completion` items reference their execution by `trace_id` and are rejected with `unknown_execution` if none exists, so the SDK repeats the `execution` item in every batch that carries that trace.
- `phase`: `start` needs `start_time`, `end` needs `end_time`, `point` uses `start_time` for both, and `complete` carries both, for operations that have already finished, such as `trace.llm_call(latency_ms=...)`. Every phase must include `kind` and `name`. The merge rules are in [database-schema.md](database-schema.md#span-merge-rules).
- `origin` is not accepted; the server sets `sdk`. Spans sent to a `runtime` or `demo` execution are rejected (`validation`).
- The server processes each value in this order: validate → redact (full value) → truncate → encrypt → write. Redaction covers `input`, `output`, `metadata`, `attributes`, `error.message` and `error.stack`.
- After each batch, the server recomputes the totals of every touched execution in the same transaction and updates `last_event_at`.
