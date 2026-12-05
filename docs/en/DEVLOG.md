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

## 2026-12-04, phase 2 (part 2): authentication and API keys

- Task: roadmap step 6, the auth module (register, login, refresh, logout, logout-all, change password, switch tenant, `/auth/me`), the `/api-keys` endpoints and API key authentication, Redis rate limiting, the principal cache and audit events. Security gates 1 and 2.
- Decisions:
  - Redis joins the dev stack: `redis:7.4-alpine`, password from `AGENTOPS_REDIS_PASSWORD` in `deploy/dev/.env`, configuration piped on stdin so the password stays out of the process list, `FLUSHALL`, `FLUSHDB`, `CONFIG` and `DEBUG` disabled, runs as the `redis` user, bound to `127.0.0.1:6379`. The tests clean up their own keys by prefix.
  - New settings: `AGENTOPS_JWT_SECRET` (at least 32 bytes), `AGENTOPS_API_KEY_PEPPERS` (a JSON object from version to pepper, each at least 32 bytes, versions 1 to 32767, the highest signs new keys) and `AGENTOPS_REDIS_URL`. Rejected values never appear in error messages.
  - The auth role also gets `INSERT (id, name, slug)` and `SELECT (name, slug)` on `tenants`, because registration creates the tenant before any tenant scope exists and `/auth/me` lists membership names. `refresh_tokens` has forced RLS and no policy, so only the auth role reads it.
  - Data access uses SQLAlchemy Core tables with explicit column lists, because the column grants (`users.password_hash`, `api_keys.secret_hash`) break ORM entity selects.
  - Login (optional) and switch-tenant are the only endpoints that take a `tenant_id`, and only to choose among the caller's own memberships.
  - Refresh and every revocation lock the user row before they touch refresh tokens. Login's final write succeeds only if `token_version` did not change during the Argon2 work.
  - Rate limiting uses a sliding window in Redis with one atomic Lua script. The auth buckets fail closed and the pre-auth and per-principal buckets fail open. IPv6 clients are keyed per /64, and Redis keys hold the SHA-256 of the normalised email, never the email.
  - The principal cache keeps `(token_version, role)` for 5 s, also caches a negative result, and reads the database when Redis is down.
  - A failed login is audited as `auth.login.failed` with a NULL tenant and a reason, never with the email.
  - The docs are updated (API contract, schema, security model).
- Adversarial review: four reviewers worked in parallel on isolated test databases, one lens each (session and token lifecycle, database privileges and isolation, abuse resistance, API keys and authorization), and proved each finding with an executed test. 13 confirmed findings, 8 distinct problems, none critical. Major: a refresh in flight survived the revocations; reuse detection missed a token rotated at the same moment; per-IP buckets used the full IPv6 address. Minor: login with the old password during a password change, control characters giving 500, tampered cursors and out-of-range dates giving 500, a rejected login using up the other buckets, an API key accepted on `/auth` routes. Each fix came with a regression test that failed on the old code. A final reviewer confirmed the fixes and found two more minor issues, both fixed. See `reviews/phase-2-security-review.md`. Gates 1 and 2 pass.
- Tests executed: 479 tests, all green, 93% branch coverage, ruff, ruff format check and strict mypy clean.
- Commits: 8c32eb6, 3048dd2, 752346e, 917434a.
- Known limitations: one Argon2 at a time per process by default (about 20 logins per second before 503); the principal cache can serve an old access token for up to 5 s after a logout-all in a narrow race; a login that overlaps a logout-all gets 401; revoking a removed member's sessions and invitations come with step 7; CORS is not configured yet; the dev `.env` holds only the database and Redis passwords, so running the API locally still needs the JWT secret and peppers.

## 2026-12-05, phase 2 (part 3): tenancy

- Task: roadmap step 7, the `/tenant` endpoints (settings, members, ownership transfer, deletion), the `/invitations` endpoints including accept, `GET /audit-logs`, and the isolation tests. Security gate 4.
- Decisions:
  - Migration 0003 adds `invitations` with `accepted_by`, `UNIQUE (tenant_id, id)`, an index on `(tenant_id, created_at DESC, id DESC)` and forced RLS. The app role reads every column except `token_hash`, inserts, and updates only `revoked_at`; the auth role reads and updates `accepted_at` and `accepted_by`. The app role also gets `UPDATE (role)` and `DELETE` on `memberships` and `UPDATE (deleted_at)` on `tenants`. The app role still creates no membership: the auth role creates them, at registration or when an invitation is accepted.
  - `api_keys.creator_removed_at` is set when the key's creator is removed, and `GET /api-keys` shows it.
  - The target's current role and the new role must be ≤ the caller's role, so only owners change or remove an owner row or grant owner. The last owner can be neither demoted nor removed (409 `last_owner`).
  - Every membership change, ownership transfer, settings change, tenant deletion and invitation creation locks the tenant row (`FOR NO KEY UPDATE`) and reads the caller's role again under that lock.
  - Removing a member deletes the membership, flags the API keys they created, revokes their pending invitations and their refresh tokens for the tenant, under the same user row lock as refresh. Demoting a member revokes their pending invitations whose role is above the new role.
  - `PATCH /tenant` uses strict types, rejects unknown fields and null values, replaces `redaction_config` and `quotas` as a whole, and writes and audits only the fields whose value changes. `allowed_providers` and quotas need owner. The provider list is a constant until Phase 3.
  - `DELETE /tenant` sets `deleted_at`, revokes every refresh token of the tenant and marks the members' cache entries stale. The purge job and crypto-shredding come with the worker.
  - Accepting an invitation answers the same 404 `invitation_invalid` for every invalid case and does not switch tenant. Invitation creation is limited to 100 per hour per tenant and accept to 10 per 15 min per user, both fail closed.
  - Invalidating the principal cache writes a `stale` marker for 5 s instead of deleting the entry, and the fill uses `SET NX`.
  - Text fields reject C0 and C1 controls, line and paragraph separators and bidi overrides.
  - `auth.tenant.switched` no longer records the previous tenant id.
  - The route permission test pins `(min_role, scope)` for every route, and WebSocket routes and mounts fail closed.
  - The docs are updated (API contract, schema, security model).
- Adversarial review: four reviewers worked in parallel on isolated test databases, one lens each (authorization, invitations, isolation and privileges, settings and abuse), and proved each finding with an executed test. 8 confirmed findings, 7 distinct problems, none critical. Major: a pending invitation outlived its inviter's demotion or removal; a request in flight could cache a removed membership back for up to 5 s; tenant deletion and settings changes trusted the role read before the lock. Minor: the route permission test missed WebSocket routes and mounts, `auth.tenant.switched` showed the previous tenant id, `retention_days: true` was stored as 1, text fields accepted C1 controls, bidi overrides and line separators. Each fix came with a regression test that failed on the old code. A final reviewer disabled each fix on a scratch copy, watched its test fail, and found two more minor issues, both fixed. See `reviews/phase-2-security-review.md`. Gate 4 passes.
- Tests executed: 616 tests, all green, 93% branch coverage, ruff, ruff format check and strict mypy clean.
- Commits: 0dc9da3, 5d002f8.
- Known limitations: a cache lookup in flight longer than the 5 s marker can still write old state back; logout-all and password change mark only the cache keys that exist when they run; an invitation accepted just before its inviter is removed keeps its role; tenant deletion only marks the tenant until the worker and `tenant_data_keys` arrive; the provider list is a code constant until Phase 3.
