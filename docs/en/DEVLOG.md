# Development log

Each unit of work adds one entry. Commit hashes are filled in once the commit exists.

## 2026-12-03, Phase 1: architecture

- Task: product specification, system architecture, schema, API contract, SDK design, security model, roadmap.
- Decisions: a modular monolith with a Celery worker; PostgreSQL with RLS as a second tenant-isolation layer; per-tenant envelope encryption of trace payloads; client-supplied trace/span IDs with server-generated row IDs and idempotent ingestion; one span table for all operation kinds (OTel-compatible IDs); deterministic and model-based evaluations stored and displayed separately. Rationale and alternatives in `architecture.md` §8.
- Environment found: Python 3.12.5 / 3.13.7, Docker 28, Node 20.18, npm 11. `uv` and a local Postgres/Redis are not installed; Postgres and Redis will run in Docker.
- Review: three independent design reviewers (security, consistency, requirement coverage) produced 77 raw findings, 9 of them critical (6 distinct after deduplication). The docs now resolve all of them; see `reviews/phase-1-architecture-review.md`. Main changes: a dedicated auth DB role for pre-tenant lookups, an invitation flow, server-generated row IDs, a full ingestion contract (per-item results, merge rules, recomputed totals), row-bound AEAD with HKDF subkeys, and a stretch list that cuts scope.
- Tests executed: none, since this phase produced only documentation.
- Known limitations: no implementation has validated the design yet. The README lists the open decisions.
- Commits: 1c0e29f, 00cf37e, e3c8c2e, 1736d04, ad380c9, bf2469f.

## 2026-12-03, bilingual docs and style

- Task: rewrite every doc in the humanized style with no double hyphen or long dash, and make French the primary language.
- Decisions: the French version sits at the root (`README.md`, `docs/`) and the English version in `README.en.md` and `docs/en/`. Markdown tables use a single hyphen per delimiter cell, SQL block comments use `#`, and Mermaid arrows use `==>`.
- Checks: no double hyphen or long dash found; every internal link and anchor resolves; a script checks FR/EN parity (inline code, numbers, table rows, identical code lines).
- Commits: ab8cb93 (English), then the commit that adds this entry.

## 2026-12-04, phase 2 (part 1): backend foundation

- Task: Python tooling, application core, database with RLS, security primitives, redaction engine, structured logging.
- Decisions:
  - `uv` installed with Homebrew; Python 3.12 pinned; ruff, strict mypy, pytest.
  - The `agentops_migrator` role bypasses RLS (operator jobs, test setup). The docs are updated.
  - The pool runs `RESET ALL` when a connection comes back, after a rollback, and commits it. `DISCARD ALL` would have broken asyncpg's prepared statement cache.
  - Redis is not in the dev stack yet; it arrives with rate limiting.
  - httpx and httpcore logs are raised to WARNING because they write full URLs, query strings included.
- Adversarial review: one reviewer per module looked for defects and proved each one with executed code. Primitives: 4 minor findings (semaphore bound to one asyncio loop, non-ASCII hash raising, unencodable password accepted by the policy, out-of-range version). Redaction: 3 major findings (super-linear card detection, secret field names left unclassified, large JSON scanned as text) and 4 minor ones. All fixed with a regression test.
- Bugs found by the tests: a session-level setting survived the return to the pool (the pool's rollback undid `RESET ALL`); FastAPI turned a body read error into 400 instead of 413; httpx logged query strings.
- Tests executed: 314 tests, all green (RLS tests included, against Postgres 16), 92% branch coverage, ruff and strict mypy clean.
- Commits: 3de82c7, 51ea1cb, 0418064, ca73087, 13ae2c7, 17b421e, 25f75ae, e165c58, 3a8fdc3, 564d633, 62c10f5.
- Known limitations: formatting is not checked automatically (ruff's check mode needs a double hyphen option); migrations do not show in coverage because Alembic loads them outside the tracer; redacting a pathological 1 MiB string takes about 1.3 s.
