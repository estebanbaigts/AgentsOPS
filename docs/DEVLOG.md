# Development Log

Entries are appended per unit of work. Commit hashes are filled in after the commit exists.

## 2026-12-03 — Phase 1: architecture

- **Task**: product specification, system architecture, schema, API contract, SDK design, security model, roadmap.
- **Decisions**: modular monolith + Celery worker; PostgreSQL with RLS as a second tenant-isolation layer; per-tenant envelope encryption of trace payloads; client-supplied trace/span IDs with server-generated row IDs and idempotent ingestion; one span table for all operation kinds (OTel-compatible IDs); deterministic and model-based evaluations stored and displayed separately. Rationale and alternatives in `architecture.md` §8.
- **Environment found**: Python 3.12.5 / 3.13.7, Docker 28, Node 20.18, npm 11. Not installed: `uv`, local Postgres/Redis (will run in Docker).
- **Review**: three independent design reviewers (security, consistency, requirement coverage) produced 77 raw findings (9 critical, 6 distinct after deduplication). All were resolved in the docs; see `reviews/phase-1-architecture-review.md`. Main changes: a dedicated auth DB role for pre-tenant lookups, an invitation flow, server-generated row IDs, a full ingestion contract (per-item results, merge rules, recomputed totals), row-bound AEAD with HKDF subkeys, and a stretch list that cuts scope.
- **Tests executed**: none (documentation only).
- **Known limitations**: implementation has not validated the design yet; open decisions are listed in the README.
