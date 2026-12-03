# Phase 1: Architecture review

Date: 2026-12-03

Method: three independent reviewers each read every design document through one lens: security, internal consistency, or coverage of the requirements. They raised 77 raw findings (9 critical, 44 major, 24 minor). After duplicates reported by several reviewers were merged, 6 distinct critical issues remained. Every finding was resolved in the docs, either by a design change or by an explicit stretch or known-limitation entry. No code existed at review time, so the review covers the design only and validates no implementation.

## Critical findings

| Finding | Resolution |
| - | - |
| RLS made pre-tenant lookups impossible (API key by prefix, refresh token by hash, memberships at login) as well as cross-tenant worker jobs, which invited a quiet bypass | Dedicated `agentops_auth` role: `BYPASSRLS`, but granted only on identity tables. Worker jobs list tenant IDs through it, then run one scoped transaction per tenant. |
| Account pre-hijacking and enumeration through "add member by email" | Invitation tokens bound to the invited email and shared out of band. Uniform 202 on invite. |
| Client-chosen execution primary key: a cross-tenant existence oracle and ingestion blocking | Server-generated row IDs. Idempotency on `(tenant_id, trace_id)` and `(tenant_id, execution_id, span_id)`. |
| No defined PENDING → RUNNING transition for SDK executions, so they could never complete | SDK executions are created RUNNING. PENDING is runtime-only. Full transition table added. |
| Span start/end upsert semantics undefined; end-only rows violated NOT NULL | Per-column merge rules; `kind` and `name` required on every phase. |
| Denormalised totals double-counted on retries; `/ingest` spans had no execution reference | Totals recomputed per batch, never incremented. Span items carry `trace_id`; the execution item is repeated in every batch; per-item results. |

## Major findings (grouped)

| Theme | Resolution |
| - | - |
| RLS predicate errors when unset; tenant lost after a commit; NULL-tenant audit inserts | `NULLIF(current_setting(..., true), '')`, `set_config(..., true)` in an `after_begin` hook, pool reset, explicit per-command audit policies. |
| Sensitive global tables (`users`, wrapped DEKs, `model_prices`) | Column grants, RLS on `tenants`, a `tenant_data_keys` table under RLS, SELECT-only prices. |
| Stale role in the JWT, removed members keep refreshing, admins can act on owners | Role read per request; refresh re-checks membership; role ≤ caller rules; owner-only owner changes. |
| Weak AAD, GCM nonce limit, no DEK versioning | HKDF per-value subkeys, row-bound AAD, versioned DEKs with a blob header. |
| Webhook SSRF (DNS rebinding, IPv6-mapped addresses, proxy env) | Webhooks moved to stretch with the full pinned-IP design. v1 notifications are in-app. |
| Tenant-controlled provider URLs; shared provider spend | Providers named from server config only; `allowed_providers` defaults to mock; per-tenant quotas. |
| Argon2 work before rate limiting; ReDoS from tenant regexes; expensive analytics | Pre-auth IP limits and a bounded hashing executor; tenant regexes moved to stretch (re2 when added); statement timeouts, range caps, concurrency limits. |
| Truncation before redaction; plaintext payloads in Celery messages; log leak paths | Redact → truncate → encrypt order; ID-only Celery tasks; stdlib logs routed through structlog; validation errors stripped of input; `hide_parameters`. |
| Agents auto-registered with NOT NULL provider/model; hot-row `last_execution_at` | Nullable provider/model with a `source` column; last execution computed. |
| Missing `UNIQUE (tenant_id, id)` for composite FKs; `uuid[]` channel references; suite deletion FK | Added the constraints; channels moved to a join table (stretch); suites archived. |
| NULL sort keys in keyset pagination; undefined cost NULL semantics; filters on non-existent columns | `created_at` default sort; NULLS LAST with bounded windows; cost semantics defined; provider/model filter via `EXISTS`; `has_error` = FAILED. |
| Celery redelivery, lost enqueue, time limits inside `asyncio.run`, loop-bound singletons | Enqueue after commit, conditional start, `asyncio.timeout`, reapers, per-task engine and clients. |
| Executions stuck RUNNING when the SDK process dies | `last_event_at` plus an abandoned-execution reaper (FAILED, `abandoned`). |
| Undefined runtime schema; undefined expected-output source; suites mutable after runs | v1 workflow schema and tool list; `expected_from` metadata; `criteria_snapshot`; trends endpoint. |
| Demo environment unreachable; no determinism | Operator CLI with a seeded RNG and a fixed time anchor; demo banner. |
| Secure deletion not designed | `DELETE /tenant`, `DELETE /executions/{id}`, crypto-shredding, an honest statement on WAL and backups. |
| Roadmap order (UI before APIs), no acceptance test, no scope cut line | Evaluations, alerts and demo moved before the frontend; final-flow e2e test as acceptance; stretch list. |
| SDK: batch bytes vs 1 MiB limit, 409/413 handling, local TLS vs the `http://` example, token keys redacted by the denylist | Byte-bounded batches and 413 splitting, per-item rejection handling, loopback-only HTTP, whole-segment key matching with a protected allowlist. |

## Minor findings

The minor findings were: API key format ambiguity (prefix alphabet, hex secret, pepper versioning), self-inflicted lockout and refresh-race logouts, origin spoofing through ingestion, the webhook URL treated as a secret, the CSRF wording, `last_used_at` write amplification, the root span owner, the partition key decision, the crypto-shredding claim on backups, the `phase: complete` event for already-finished calls, the missing auth screens, and the README open-decisions reference. The corresponding documents address all of them.

## Accepted residual risks
Listed in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).
