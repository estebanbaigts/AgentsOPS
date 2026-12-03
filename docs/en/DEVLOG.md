# Development log

Each unit of work adds one entry. Commit hashes are filled in once the commit exists.

## 2026-12-03, Phase 1: architecture

- Task: product specification, system architecture, schema, API contract, SDK design, security model, roadmap.
- Decisions: a modular monolith with a Celery worker; PostgreSQL with RLS as a second tenant-isolation layer; per-tenant envelope encryption of trace payloads; client-supplied trace/span IDs with server-generated row IDs and idempotent ingestion; one span table for all operation kinds (OTel-compatible IDs); deterministic and model-based evaluations stored and displayed separately. Rationale and alternatives in `architecture.md` §8.
- Environment found: Python 3.12.5 / 3.13.7, Docker 28, Node 20.18, npm 11. `uv` and a local Postgres/Redis are not installed; Postgres and Redis will run in Docker.
- Review: three independent design reviewers (security, consistency, requirement coverage) produced 77 raw findings, 9 of them critical (6 distinct after deduplication). The docs now resolve all of them; see `reviews/phase-1-architecture-review.md`. Main changes: a dedicated auth DB role for pre-tenant lookups, an invitation flow, server-generated row IDs, a full ingestion contract (per-item results, merge rules, recomputed totals), row-bound AEAD with HKDF subkeys, and a stretch list that cuts scope.
- Tests executed: none, since this phase produced only documentation.
- Known limitations: no implementation has validated the design yet. The README lists the open decisions.
