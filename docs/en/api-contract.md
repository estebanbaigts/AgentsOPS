# API contract (v1)

Base path: `/api/v1`. JSON only. Once the API is implemented, the OpenAPI document that FastAPI generates (`/api/v1/openapi.json`) is the source of truth. This file fixes the conventions and the endpoint list.

## Conventions

Two kinds of credentials authenticate requests:
- UI: `Authorization: Bearer <access JWT>` (15 min). `POST /auth/refresh` reads the httpOnly `agentops_refresh` cookie (`Secure`, `SameSite=Strict`, path `/api/v1/auth`) and requires the header `X-AgentOps-Client: web`. That header forces a CORS preflight, and CORS allows only the UI origin.
- SDK and machines: `Authorization: Bearer aok_<prefix>_<secret>` (API key). Scopes are `ingest` (write executions, spans and completions) and `read` (read endpoints). API keys cannot call `/auth/*` or the member, invitation, key and tenant administration endpoints.

The tenant always comes from the credential. No endpoint accepts `tenant_id` in a path, query or body. A user with several memberships picks the active tenant at login or through `POST /auth/switch-tenant`, which issues a new token pair.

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
- A resource from another tenant and a missing resource both return 404, never 403, so IDs cannot be probed. 403 means the resource is yours but your role or scope does not allow the action.
- 429 responses include `Retry-After`.

Time filters are `from` and `to`, in ISO-8601 with a timezone. The maximum range is 366 days for execution-level queries, and 90 days for span-level analytics and for sorting by duration or cost.

Limits: the request body is at most 1 MiB (413 otherwise), an ingestion batch is at most 500 items, and any single payload field is at most 256 KiB. Larger values are redacted first and then truncated with a `"agentops.truncated": true` marker.

## Endpoints

The Access column gives the minimum role for user tokens (`viewer` < `member` < `admin` < `owner`) and, after a slash, the API key scope. An entry with no scope means API keys are refused.

### Auth
| Method | Path | Access | Notes |
| - | - | - | - |
| POST | /auth/register | public | Creates a user and a tenant, and the caller becomes owner. Pre-auth IP rate limit. If the email is taken, the response is a generic 409 (enumeration through register is a documented limitation, mitigated by rate limits). |
| POST | /auth/login | public | Per-IP and per-(email, IP) throttling, a global per-email slowdown, no hard lockout. An unknown email and a wrong password get the same response with similar timing. |
| POST | /auth/refresh | cookie | Rotates the token. Requires a live membership and an active user. Reusing a rotated token revokes the family, unless it is the immediately previous token within 30 s: that returns 409 `refresh_in_progress` and the client retries with its newest cookie. |
| POST | /auth/logout | user | Revokes the current refresh family. |
| POST | /auth/logout-all | user | Bumps `token_version` and revokes every family. |
| POST | /auth/switch-tenant | user | The caller must be a member of the target tenant. |
| POST | /auth/change-password | user | Bumps `token_version`. |
| GET | /auth/me | user | User, active tenant, role, memberships. |
| POST | /invitations/accept | user | Body: invitation token. Accepted only if the logged-in user's email equals the invited email. |

### Tenant administration
| Method | Path | Access |
| - | - | - |
| GET | /tenant | viewer |
| PATCH | /tenant | admin for retention and redaction config. Owner for `allowed_providers` and quotas. |
| DELETE | /tenant | owner. The body must repeat the tenant slug. |
| GET | /tenant/members | admin |
| PATCH | /tenant/members/{user_id} | admin. The target's current role and the new role must both be ≤ the caller's role. Only owners can change owner rows. The last owner cannot be demoted. |
| DELETE | /tenant/members/{user_id} | admin, same rules. Revokes the member's refresh families for this tenant and flags the API keys they created. |
| POST | /tenant/transfer-ownership | owner |
| POST | /invitations | admin. Returns 202 with the same body whether or not the email has an account. The invitation token is shown once and is shared out of band (no email delivery in v1). Role ≤ caller's role, and owner is not invitable. |
| GET / DELETE | /invitations, /invitations/{id} | admin |
| GET | /api-keys | admin |
| POST | /api-keys | admin. Returns the full key once. |
| DELETE | /api-keys/{id} | admin. Revokes the key. |
| GET | /audit-logs | admin |

### Agents
| Method | Path | Access |
| - | - | - |
| POST | /agents | member |
| GET | /agents | viewer / read. Filters: `status`, `provider`, `source`, `q` (name prefix). |
| GET | /agents/{agent_id} | viewer / read. Includes computed stats: executions, success rate, last execution, avg latency, cost. |
| PATCH | /agents/{agent_id} | member |
| POST | /agents/{agent_id}/activate, /deactivate | member |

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
