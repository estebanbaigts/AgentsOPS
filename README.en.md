# AgentOps

Version française : [README.md](README.md)

AgentOps is an observability, evaluation and reliability platform for AI agents. It records traces of every LLM call and tool call, tracks tokens and cost, analyses failures, runs evaluations and fires alerts. A Python SDK instruments your own agents.

## Status

Phase 1 (architecture) is approved. Phase 2 (backend foundation) is complete, pending the end of phase checkpoint. Phase 3 (observability and runtime) is complete, and the user approved its checkpoint on 2026-12-20: model prices, the cost lookup, analytics, the LLM providers, the Celery worker with the abandoned execution reaper, and the execution runtime (workflow definitions, then runs with their quotas and reapers) are done, and security gate 5 passes. Phase 4, the Python SDK, is complete, pending the end of phase checkpoint: the SDK core (step 1), the transport that sends the data (step 2) and the integration tests against a real backend server (step 3) are done, and the Phase 4 security review is closed. This section lists only what is implemented and validated, and it is updated at the end of each phase.

| Area | State |
| - | - |
| Architecture and design docs | Approved (3-lens design review, 77 findings resolved) |
| Backend: tooling, core, database with RLS, security primitives, redaction, logging | Implemented and tested (314 tests, 92% coverage) |
| Backend: authentication and API keys | Implemented and tested (479 tests, 93% coverage) |
| Backend: tenants (members, invitations, settings, audit logs, RBAC) | Implemented and tested (616 tests, 93% coverage) |
| Backend: agents | Implemented and tested (725 tests, 93% coverage) |
| Backend: executions, ingestion and trace encryption | Implemented and tested (918 tests, 94% coverage) |
| Backend: model prices and cost lookup | Implemented and tested (978 tests, 94% coverage) |
| Backend: analytics | Implemented and tested (1015 tests, 94% coverage) |
| Backend: LLM providers (mock, OpenAI compatible, Anthropic) | Implemented and tested (1244 tests, 95% coverage) |
| Backend: Celery worker, beat and abandoned execution reaper | Implemented and tested (1271 tests, 95% coverage) |
| Backend: runtime workflow definitions (step 5a) | Implemented and tested (1442 tests, 95% coverage) |
| Backend: workflow runs, runner, quotas and runtime reaper (step 5b) | Implemented and tested (1544 tests, 95% coverage) |
| SDK: core (traces, spans, `llm_call`, `log_event`, serialisation, client side redaction), Phase 4 step 1 | Implemented and tested (158 SDK tests, 99% coverage; 101 backend contract tests, 1645 backend tests in total) |
| SDK: transport (thread, batches, retries, `flush`, `shutdown`, `atexit`, fork safety), Phase 4 step 2 | Implemented and tested (248 SDK tests, 99% coverage; 102 backend contract tests, 1646 backend tests in total) |
| SDK: integration tests against a real uvicorn server, Phase 4 step 3 | Implemented and tested (4 integration tests; 106 backend contract tests, 1650 backend tests in total) |
| Frontend, infra | Not started |

## Documentation

- [Architecture and product spec](docs/en/architecture.md)
- [Database schema](docs/en/database-schema.md)
- [API contract](docs/en/api-contract.md)
- [Python SDK design](docs/en/sdk-design.md)
- [Security and threat model](docs/en/security-model.md)
- [Phase 1 architecture review](docs/en/reviews/phase-1-architecture-review.md)
- [Phase 2 security review](docs/en/reviews/phase-2-security-review.md)
- [Phase 3 security review](docs/en/reviews/phase-3-security-review.md)
- [Phase 4 security review](docs/en/reviews/phase-4-security-review.md)
- [Roadmap](docs/en/roadmap.md)
- [Development log](docs/en/DEVLOG.md)

## Open decisions

These defaults were approved with Phase 1:

1. Python tooling: `uv`, with a hash-pinned lockfile, installed with `brew install uv`.
2. Task queue: Celery, with an `asyncio.run` bridge for each task. The alternative, arq, is in maintenance mode.
3. Stale SDK execution timeout: 30 minutes without a new span → FAILED (`abandoned`).
4. v1 notifications: in-app only. Webhooks are in the stretch list.
5. Scope line: the [stretch list](docs/en/roadmap.md#stretch-only-after-the-final-flow-passes) is built only after the end-to-end final flow passes.
6. Default retention: 30 days per tenant, configurable from 1 to 3650.

## Planned stack

- Backend: Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), PostgreSQL 16, Redis 7, Celery, Alembic, pytest.
- Frontend: React, TypeScript, Vite, Tailwind CSS, Recharts.
- Infra: Docker Compose, Caddy (TLS), structured JSON logs, an OpenTelemetry-compatible trace model.
