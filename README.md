# AgentOps

AgentOps is an observability, evaluation and reliability platform for AI agents. It records traces of every LLM call and tool call, tracks tokens and cost, analyses failures, runs evaluations and fires alerts. A Python SDK instruments your own agents.

## Status

**Phase 1 (architecture) is under review.** No application code exists yet. This section lists only what is implemented and validated, and is updated at the end of each phase.

| Area | State |
|---|---|
| Architecture & design docs | Reviewed (3-lens design review, 77 findings resolved), awaiting approval |
| Backend, SDK, frontend, infra | Not started |

## Documentation

- [Architecture & product spec](docs/architecture.md)
- [Database schema](docs/database-schema.md)
- [API contract](docs/api-contract.md)
- [Python SDK design](docs/sdk-design.md)
- [Security & threat model](docs/security-model.md)
- [Phase 1 architecture review](docs/reviews/phase-1-architecture-review.md)
- [Roadmap](docs/roadmap.md)
- [Development log](docs/DEVLOG.md)

## Open decisions

Approving Phase 1 approves the default chosen for each of these:

1. **Python tooling**: `uv`, with a hash-pinned lockfile. It is not installed on the dev machine yet; it would be installed with `brew install uv`.
2. **Task queue**: Celery, using an `asyncio.run` bridge for each task (the alternative is arq, which is in maintenance mode).
3. **Stale SDK execution timeout**: 30 minutes without a new span → FAILED (`abandoned`).
4. **v1 notifications**: in-app only. Webhooks are in the stretch list.
5. **Scope line**: the [stretch list](docs/roadmap.md#stretch-only-after-the-final-flow-passes) is built only after the end-to-end final flow passes.
6. **Default retention**: 30 days per tenant, configurable from 1 to 3650.

## Planned stack

- **Backend**: Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), PostgreSQL 16, Redis 7, Celery, Alembic, pytest.
- **Frontend**: React, TypeScript, Vite, Tailwind CSS, Recharts.
- **Infra**: Docker Compose, Caddy (TLS), structured JSON logs, an OpenTelemetry-compatible trace model.
