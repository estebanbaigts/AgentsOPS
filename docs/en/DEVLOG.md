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

## 2026-12-06, phase 2 (part 4): agents

- Task: roadmap step 8, the agents module: the `agents` table and the `/agents` endpoints (create, list, read, update, activate, deactivate).
- Decisions:
  - Migration 0004 adds `agents` with CHECK constraints that mirror the API limits (name 1 to 100 characters, description up to 2000, provider up to 64, model up to 128) and `jsonb_typeof(config) = 'object'`, an index on `(tenant_id, created_at DESC, id DESC)`, an index on `(tenant_id, name text_pattern_ops)` for the name prefix filter, and forced RLS. The app role reads, inserts and updates `name`, `description`, `provider`, `model`, `status`, `config` and `updated_at`, and cannot delete. The auth role gets no grant.
  - An agent created from the API gets `source = ui` and `status = active`. Status changes only through activate and deactivate, which are idempotent, and neither `status` nor `source` can be patched. API keys cannot create or change agents (403).
  - `provider` is descriptive: it is stripped, lowercased and must match `^[a-z0-9][a-z0-9._-]{0,63}$`. It is not checked against `allowed_providers`, which govern the server side LLM calls of Phase 3.
  - `q` is a literal, case sensitive name prefix.
  - `config` is rejected instead of redacted, because viewers and `read` keys see it as stored. It is limited to 16 KiB and a depth of 8. A URL gets 422 `config_url`, and anything the redaction engine finds with the tenant's settings gets 422 `config_secret`. Object keys go through the secret detectors as well, strings that hold JSON are decoded and checked, and JSON inside a string that repeats a key gets 422. Errors never echo the rejected value.
  - PATCH compares values as jsonb stores them and writes and audits only the fields that change. `agent.updated` records the names of the changed fields, never the config content.
  - Computed statistics (executions, success rate, last execution, latency, cost) wait for the executions step, because the `executions` table does not exist yet.
  - The route permission table and the gate 4 isolation tests now cover agents: B's agent ids give 404 to A's token and read key, mutations with a read key give 403, lists show only A's agents, and the schema guard checks `agents`.
  - The docs are updated (API contract, schema, security model).
- Adversarial review: three reviewers, one lens each (authorization and isolation, config and text validation, contract and correctness). 6 findings, 4 distinct problems, none critical. Major: an API key used as an object key in `config` was stored and shown to readers (keys now go through the secret detectors); a NUL in a config string gave 500 instead of 422. Minor: changing `true` to `1` in `config` was treated as no change; an escaped URL inside a JSON string got past the URL check. The authorization and isolation probes found no defect. A final reviewer disabled each fix, watched its test fail, and found four more issues, all fixed: a repeated key in embedded JSON hid a URL (major) or a secret (major) from the checks, a number that jsonb rewrites in `config` counted as a change, and a JSON string literal could hide an escaped URL.
- Tests executed: 725 tests, all green, 93% branch coverage, ruff, ruff format check and strict mypy clean.
- Commits: 115920b, 25f05be.
- Known limitations: the redaction engine is heuristic, so a secret in an unknown format can still be stored in `config`; embedded JSON with a repeated key is always rejected, even when the repeat is harmless; agents return no computed statistics until the executions step.

## 2026-12-07, phase 2 (part 5): executions, ingestion and trace encryption

- Task: roadmap step 9, the executions module: the `tenant_data_keys`, `executions` and `spans` tables, the `/executions` endpoints, `/ingest`, the span merge rules, the totals recomputation and the agent statistics. Security gate 3.
- Decisions:
  - The settings gain `master_key` (base64 of exactly 32 bytes) and `master_key_id`. Migration 0005 adds `tenant_data_keys`, `executions` and `spans` with hex CHECKs on `trace_id` and `span_id`, `jsonb_typeof = 'object'` on `metadata` and `attributes`, and forced RLS. The app role inserts and reads data keys but cannot update or delete them, and updates only the mutable columns of `executions` and `spans`. The auth role gets no grant. `workflow_id` and `price_id` get their foreign keys with the runtime and the price table.
  - A tenant gets its data key on its first write through the execution routes. Keys are never cached, encryption uses the highest version not retired, and decryption reads the version from the blob header and the `master_key_id` from the key row.
  - `trace_id` is optional on `POST /executions` (the server generates one) and required in every `/ingest` item. A replay returns 200 with the existing row. An unknown `agent_name` registers an agent with `source = sdk`.
  - A tenant holds at most 1000 agents, on `POST /agents` and auto-registration alike (409 `agent_limit`, rejection code `agent_limit`). Creation takes a per tenant advisory lock, inserts, then counts, so a name that already exists is never refused. `/ingest` takes that lock before any execution row lock.
  - Names, error types and object keys are stored in plaintext, so a secret in one, keys of JSON held in strings included, rejects the request or item. Client attribute keys that start with `agentops.` are dropped. `metadata` and `attributes` are capped at 256 KiB in the text jsonb stores, with floats counted in fixed point, and the server markers are added after the cap.
  - Merge rules: `kind` and `name` come from the first event, a switch to or from `llm_call` is rejected, `status` keeps the first value other than `unset`, `attempt` the first value other than 1, payloads and costs the first non-null value. `agentops.start_missing` goes away once a start time is known.
  - `cost_source` is `client_reported` or `unknown_model` until Phase 3 computes prices. Totals count `llm_call` spans only and are recomputed in the batch's transaction.
  - `/complete` accepts `COMPLETED` and `FAILED`. Cancel is a member action that refuses API keys, and deleting an execution is an admin action audited as `execution.deleted`. A key without `read` gets only `id`, `trace_id` and `status` from a replay and from `/complete`.
  - `/events` is paged by 20 spans at most, and `/trace` returns the tree and per kind totals without payloads or attributes.
  - A deadlock reruns the whole transaction, up to 3 attempts. Writes set `lock_timeout` to 5 s, and a longer wait answers 503 with `Retry-After: 1`.
  - `GET /agents/{agent_id}` returns `stats`: executions, success rate, last execution, median duration and total cost. The success rate and the median count COMPLETED and FAILED only, since a cancel comes from a user, which matches the analytics definition.
  - The docs are updated (API contract, schema, architecture, security model).
- Adversarial review: first round with three reviewers, one lens each (ingestion and merge, encryption and redaction, authorization and isolation). 10 confirmed findings, none critical. Major: two concurrent batches deadlocked and one returned 500; `/events` and `/trace` decrypted every span into one unbounded response; merged attributes could pass the 256 KiB cap; secrets used as object keys were not redacted. Minor: crafted query values gave 500, `cost_source` followed the event's kind, `start_missing` and `attempt` were merged wrong, names and error types skipped redaction, an ingest only key could read a summary by replaying a `trace_id`. The tenth, unlimited agents through auto-registration, was rejected by the fixer and settled by the lead with the 1000 agent cap. A recheck disabled each fix, watched its test fail, and found four more, all fixed: the advisory locks added against the deadlock exhausted the lock table (major, replaced by the deadlock rerun), `/complete` still showed the summary to an ingest only key (major), a cost cursor with a huge exponent gave 500, and text holding `\u0000` was refused as NUL. A second round (round 1 fixes, gate 3, load) found 9 more: 8 fixed, among them a second cap unit, secrets as keys of JSON text, unknown keys echoed in errors, crossing batches that registered agents, a long lock wait giving 500 and zero costs with huge exponents. The ninth, the GIN index unused under RLS, is a performance matter: the lead keeps the index and accepts the scan until real volumes are measured. The final gate killed 18 of 19 mutants and found 3 more, all fixed: floats measured as Python prints them let attributes reach 16 times the cap (major), the cap dropped the server markers, and one test did not protect the decoding of JSON keys. See `reviews/phase-2-security-review.md`. Gate 3 passes.
- Tests executed: 918 tests, all green, 94% coverage (99% on the executions module), ruff, ruff format check and strict mypy clean.
- Commits: d0bf4a3, 07ee464, then the commit that adds this entry.
- Known limitations: redaction stays heuristic for plaintext names, keys and metadata; NUL is kept only inside encrypted payloads; a third deadlock in a row returns 500; batches that register new agents for one tenant run one after another and can get 503 after 5 s, which the SDK retries (accepted, since a name is registered once and reused after that); the GIN index on `executions.metadata` is unused under RLS (accepted until real volumes are measured); `AGENTOPS_MASTER_KEY` and `AGENTOPS_MASTER_KEY_ID` are not wired into a deployed app yet, and key rotation is not implemented.

## 2026-12-08, phase 3 (part 1): model prices and cost lookup

- Task: Phase 3 step 1, the price table and the cost lookup: migration 0006, the seed prices, `GET /model-prices` and computed costs at ingestion.
- Decisions:
  - Migration 0006 adds `model_prices`, global reference data with no `tenant_id` and no RLS. CHECKs cover the provider pattern, the model length (1 to 128), non negative prices and the source note length (1 to 500), with `UNIQUE (provider, model, effective_from)`. The app role can only read it, and the auth role gets no grant. `spans.price_id` gets its foreign key, `ON DELETE RESTRICT`, so a price in use cannot be deleted. The downgrade clears `spans.price_id` first, because the next upgrade seeds the rows again with new ids.
  - The seed is a JSON file inside the package, loaded by the migration: 15 Anthropic prices (`effective_from` 2026-11-03, the date of the cached pricing table), 12 OpenAI prices (`effective_from` 2026-12-08, the day they were checked) and two synthetic `mock` prices. A shipped seed file never changes, and a price change comes as a new dated file and a new migration.
  - The lookup prices a span for the UTC date of its end, else its start. An exact `(provider, model)` match wins, even over a newer prefix row. A prefix applies only when the rest of the name is a dated or alias suffix (`-20240806`, `-2024-08-06`, `-latest`, or the same after `@`), so `gpt-4o-mini` never prices as `gpt-4o`. With that suffix, at most one prefix can match, so the longest prefix rule never decides anything. The pattern uses `[0-9]`, so Unicode digits never count as a date.
  - Costs are rounded half to even to 6 decimals and capped at 99999999.999999, the column and totals cap, not the 1000000 limit on client costs.
  - A computed price wins over the client's `usage.cost_usd`, which is kept only when no price applies. `price_id` follows the first cost, like `cost_source`.
  - The lookup prices the span as the upsert will merge it: the stored provider, model and token counts win over the event's. A `start` with the attributes and an `end` with only usage is therefore priced, and the price always belongs to the stored model.
  - Each request loads the whole price table in one query, at its first span to price, so a 500 span batch and an `/events` batch issue at most one price query each (one more if a deadlock reruns the request), and there is no cache to clear in tests. A `shortcut:` comment marks the place to filter by provider once the table grows.
  - `GET /model-prices` is open to viewers and `read` keys, ordered by provider, model, then `effective_from` descending, with `provider` and `model` filters. Its cursor accepts up to 2048 characters instead of the shared 256, because it carries a model name of up to 128 characters.
  - The route permission table pins `GET /model-prices` to `(viewer, read)`. The isolation schema guard lists only tables with a `tenant_id`, so it needed no change.
  - The docs are updated (API contract, schema, architecture, security model).
- Adversarial review: three lenses (cost, access, load). 7 findings, 5 distinct problems, none critical. Major: a `start` event with the attributes followed by an `end` event with only usage was not priced; the 0006 downgrade left `spans.price_id` pointing at deleted rows, so the next upgrade failed on the foreign key (raised by all three lenses). Minor: a model that changed between events got the price of a model other than the stored one; the Anthropic rows started on 2026-12-08, so earlier spans, the documented ingestion example included, were not priced; the seed missed `claude-opus-4-6`, `claude-mythos-5-2` and `claude-mythos-5-1`. Each fix has a regression test. The final gate disabled each fix and each core lookup rule on a scratch copy and saw a test fail every time. It found two minor test gaps, both closed: no test had a valid suffix followed by more text, and no test checked that the stored token counts are used. The mutants that survived change nothing, because only one prefix can ever match and a computed `price_id` exists only when the stored cost is NULL.
- Tests executed: 978 tests, all green, 94% coverage (100% on `modules/pricing` and `modules/executions/ingest.py`), ruff, ruff format check and strict mypy clean.
- Commits: 9504fe8, then the commit that adds this entry.
- Known limitations: costs are list price estimates with no batch or caching discount, and the seed holds the base rate, so long prompts on Haiku 5.5, GPT-5.5 and GPT-5.4 are under-priced; a price change needs a new seed file and migration; spans dated before a model's first `effective_from` are not priced, so backfilled history is not either; each batch reads the whole price table; real SDK traffic is not tested yet.
