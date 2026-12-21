# Development roadmap

Each phase ends with a review checkpoint covering implementation, validation, security, git state and the next step. The next phase starts only after the user approves the checkpoint. The planned steps are units of work and do not set a target number of commits.

## Phase 1: Architecture (this phase)
Docs: [architecture](architecture.md), [database schema](database-schema.md), [API contract](api-contract.md), [SDK design](sdk-design.md), [security model](security-model.md), [architecture review](reviews/phase-1-architecture-review.md), this roadmap, [development log](DEVLOG.md).

Gate: the user approves the architecture and the open decisions in the [README](../../README.en.md#open-decisions).

## Phase 2: Backend foundation
1. Tooling: `backend/` pyproject with uv, ruff, mypy (strict), pytest with coverage, pre-commit.
2. Core: settings (pydantic-settings, rejects weak secrets in production), structlog JSON logging with stdlib routing, RFC 7807 errors, app factory, health endpoints.
3. Database: async SQLAlchemy, Alembic, the three DB roles, RLS policies, a tenant-scoped session (`after_begin` hook), a dev docker compose for Postgres and Redis, and RLS tests (no tenant gives zero rows; a double commit stays scoped).
4. Security primitives, each with unit tests: argon2id, JWT, refresh rotation, API keys, envelope encryption with HKDF subkeys.
5. Redaction engine with a test corpus (must-redact and must-not-redact cases, secrets cut at the truncation boundary).
6. Auth module: register, login, refresh, logout, change password, throttling, audit events. Gates 1 and 2.
7. Tenancy: invitations, members, RBAC dependency, route-permission coverage test, role matrix test. Gate 4: cross-tenant tests for every resource.
8. Agents module.
9. Executions: state machine, `/ingest` with per-item results and merge rules, completion, cancel, delete, totals recomputation. Gate 3.

## Phase 3: Observability and runtime
Trace tree, analytics endpoints with their definitions and isolation tests, LLM provider abstraction (mock, OpenAI-compatible, Anthropic), pricing table and cost lookup, Celery worker, execution runtime (v1 workflow schema, timeouts, retries, cancellation, quotas), and reapers (stale PENDING, abandoned RUNNING, deadline). Gate 5.

## Phase 4: SDK
The `sdk/` package: sync and async context managers, a transport with batching, backoff, per-item handling and 413 splitting, redaction, and `log_event` pairing. Unit tests, plus integration tests against a real backend server (uvicorn on loopback; the run against the docker image comes with the infra phase).

## Phase 5: Evaluations, alerts and demo (backend)
Evaluators (deterministic and model-based, kept separate), suites, runs, results, compare and trends. Alert rules with beat evaluation and conditional transitions, and in-app alert history. A deterministic demo simulator, run with the operator CLI command `agentops-server demo seed 42`: it creates or resets an `is_demo` tenant, prints a generated owner password once, and writes through the same ingestion and runtime services with `MockProvider`, seeded IDs and timestamps anchored to UTC midnight.

## Phase 6: Frontend
Vite, React, TypeScript, Tailwind, Recharts and TanStack Query, with a typed client generated from OpenAPI. Screens: login, register, tenant switch, invitation accept; Overview; Agents; Executions; Execution Inspector (timeline, trace tree, event inspector, I/O viewer, errors); Traces; Analytics; Evaluations; Alerts; Settings (members, invitations, API keys with a copy-once dialog, retention, redaction, providers). Also a demo banner and origin badges.

## Phase 7: Production readiness
Production Dockerfiles (non-root, pinned), compose with Caddy TLS, CI (ruff, mypy, pytest with Postgres and Redis services, coverage, Bandit, pip-audit, Semgrep, npm audit, frontend typecheck and build), the retention job, a deployment guide, and a threat-model update.

Acceptance: the final-flow end-to-end test passes against docker compose. Gate 6, including an OWASP ZAP baseline scan.

## Stretch (only after the final flow passes)
- Webhook notification channels (pinned-IP SSRF guard, port 443 only, `trust_env=False`, timestamped HMAC signatures, encrypted URLs).
- OTLP/JSON trace export (IDs and attributes are already OTel-compatible).
- Critical-path analysis in the trace view.
- Opt-in SDK wrappers for the `openai` and `anthropic` clients.
- Tenant-defined regex redaction rules (executed with `google-re2`, with caps on patterns and bytes).
- Analytics rollups and monthly partitioning of `spans`.
- Email delivery (verification, invitations), SSO, and a KMS-backed master key.
