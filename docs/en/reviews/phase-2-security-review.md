# Phase 2: Security review

This document covers the security gates reached in Phase 2. Gates 1, 2, 4 and 3 are reviewed below, in the order they were reached.

## Gates 1 and 2: authentication and API keys

Date: 2026-12-04

### Scope

Roadmap step 6: register, login, refresh, logout, logout-all, change password, switch tenant, `/auth/me`, the `/api-keys` endpoints, API key authentication, Redis rate limiting, the principal cache, audit events and the identity tables with their grants. Commits 8c32eb6, 3048dd2, 752346e and 917434a.

### Method

Four reviewers worked in parallel, each on its own isolated test database and with one lens: session and token lifecycle, database privileges and isolation, abuse resistance, and API keys and authorization. A finding counted only when an executed test proved it. The reviewers confirmed 13 findings, which come down to 8 distinct problems. None is critical.

Before each fix, the fixer wrote a regression test and saw it fail on the old code. A final reviewer then checked the fixes. For the user row lock, it disabled the lock and watched the race tests fail. It also found two new minor issues, both fixed (last two rows of the table).

### Findings

| Severity | Problem | Fix | Regression test |
| - | - | - | - |
| Major | A refresh already in flight survived logout-all, change-password, logout and switch-tenant, and left a live refresh token. Two reviewers reported it. | Refresh and every revocation lock the user row (`SELECT ... FOR NO KEY UPDATE`) before they touch refresh tokens. | Pause a refresh after it takes the lock, run each revocation, then check that the token this refresh issued gets 401. |
| Major | Reuse detection missed a token rotated at the same moment. | The same user row lock. | After the grace period, replay an old token while its successor is being rotated, and check that the whole family ends revoked. |
| Major | The per-IP buckets used the full IPv6 address, so one client with a /64 got unlimited fresh buckets. | IPv6 clients are keyed per /64, and IPv4-mapped addresses as IPv4. | Send requests from many addresses of one /64 and check that they share one bucket. |
| Minor | A login with the old password could still succeed while the password was being changed. | Login's final write succeeds only if `token_version` did not change during the Argon2 work. | Change the password while a login with the old password is verifying it, and check that the login fails. |
| Minor | A NUL or other control character in the register, login or API key name fields reached Postgres and returned 500. | Rejected at validation with 422. | Send each field with a control character and expect 422. |
| Minor | Some tampered pagination cursors, and an `expires_at` past year 9999 once converted to UTC, returned 500. | Both return 422. | Send each malformed cursor and the out-of-range date, and expect 422. |
| Minor | A login rejected by one bucket still used up the victim's other buckets. | One Lua script checks the three login buckets and records the hit in all of them or in none. | Fill one bucket, send more attempts, and check that the other buckets did not move. |
| Minor | Register, login and refresh accepted an `aok_` API key as bearer. | Every `/auth` route answers 403 to an `aok_` bearer. | Call each `/auth` route with an API key and expect 403. |
| Minor (final review) | Overlapping logins of a user whose hash needed a rehash got a 401. | The login guard checks `token_version` only. | Run two logins at once for a user with an outdated hash, and check that both succeed. |
| Minor (final review) | The lock in switch-tenant had no regression test. | Test added. | Run switch-tenant while a refresh is in flight and check that the token the refresh issued gets 401. |

### Verdict

Gate 1 (authentication complete) and gate 2 (API keys introduced) pass: no critical finding, and no major finding is still open.

Tests at the end of the step: 479 passing, 93% branch coverage, ruff, ruff format check and strict mypy clean.

### Residual risks

- Password hashing runs one Argon2 at a time per process by default (`configure_hashing_concurrency` is not wired to a setting yet), so one process serves about 20 logins per second before answering 503. This is tuned at deployment (Phase 7).
- Principal cache: a request that read the database just before a logout-all commit can write the old state back after the invalidation. The old access token can then work for up to 5 s. The design accepts this, since the cache lasts a few seconds.
- An unknown API key prefix is rejected slightly faster than a known prefix with a wrong secret. The prefix space is 36^8 and the secret is 256 bits, so this timing does not help guess a key.
- A correct login that overlaps a logout-all of the same user gets 401 and must be retried.
- Registration still reveals whether an email has an account (409), as already documented.
- Revoking a removed member's refresh families, flagging their API keys, and invitations arrive with the tenancy step (step 7), along with the member endpoints (done in step 7, see gate 4).
- CORS is not configured yet (frontend phase), and the CSRF defence of `/auth/refresh` relies on it.
- The dev `.env` only holds the database and Redis passwords. The tests generate their own JWT secret and peppers, so running the API locally needs those settings, which come with the run setup.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).

## Gate 4: multi-tenancy

Date: 2026-12-05

### Scope

Roadmap step 7: the `/tenant` endpoints (settings, members, ownership transfer, deletion), the `/invitations` endpoints including accept, `GET /audit-logs`, migration 0003 (the `invitations` table, `api_keys.creator_removed_at`, and the new grants on `memberships` and `tenants`), the principal cache invalidation and the route permission tests. Commits 0dc9da3 and 5d002f8.

### Method

Four reviewers worked in parallel, each on its own isolated test database and with one lens: authorization, invitations, isolation and privileges, and settings and abuse. A finding counted only when an executed test proved it. The reviewers confirmed 8 findings, which come down to 7 distinct problems. None is critical.

Before each fix, the fixer wrote a regression test and saw it fail on the old code. A final reviewer then disabled each fix on a scratch copy and watched its test fail. It also found two new minor issues, both fixed (last two rows of the table).

The isolation tests set up two fully populated tenants. With tenant A's owner token and A's `read` API key, every endpoint that takes an id gets 404 for B's ids, every list returns only A's rows, and `GET /tenant` returns A. A user of A who accepts a B invitation token issued for another email gets 404, and audit details never name another tenant. A schema guard queries `pg_catalog`: every public table with a `tenant_id` column, and `tenants`, has RLS enabled and forced and a policy for `agentops_app`. `refresh_tokens` is the one documented exception (forced RLS, no policy).

### Findings

| Severity | Problem | Fix | Regression test |
| - | - | - | - |
| Major | A pending invitation outlived the demotion or removal of the admin who created it, so that admin could get an admin seat back through an address they control. Two reviewers reported it. | Removing a member revokes their pending invitations, and demoting one revokes those whose role is above the new role. Invitation creation reads the caller's role again under the tenant row lock. | Remove the inviter, or demote them below the invitation's role, and check that their pending invitations end revoked. Remove an admin while their invitation request waits for the tenant lock, and expect 403. |
| Major | A request in flight when a member was removed or the tenant deleted could write the old membership back into the principal cache, so the removed member's access token kept working for up to 5 s. | Invalidation writes a `stale` marker for 5 s instead of deleting the entry, the fill uses `SET NX`, and a lookup that finds the marker reads the database without caching. | Pause a principal lookup after its database read, remove or demote the member or delete the tenant, let the lookup finish, then check that the old access token gets 401 (403 after a demotion). |
| Major | Tenant deletion and settings changes trusted the role read before the lock, so an owner removed or demoted while the request waited could still delete the tenant or change owner settings. | Every membership change, ownership transfer, settings change, tenant deletion and invitation creation reads the caller's role again under the tenant row lock. | Hold the tenant row lock, queue the caller's removal or demotion and then the caller's deletion or settings change, release the lock, and expect 403 with nothing applied. |
| Minor | The route permission test did not see WebSocket routes or mounted sub applications. | They fail closed: the test fails unless they are in the public list. | Add a WebSocket route and a mount to the app and check that the test reports both. |
| Minor | `auth.tenant.switched` showed the previous tenant id to the target tenant's admins. | The event no longer records the previous tenant. | Switch tenant, read `/audit-logs` as an admin of the target tenant, and check that the previous tenant id appears nowhere. |
| Minor | Lax type coercion stored `retention_days: true` as 1. | Strict types: `true` or `"5"` for an integer and `"yes"` for a boolean get 422. | Send each coerced value and expect 422 with the tenant unchanged. |
| Minor | Text fields accepted C1 controls, bidi overrides and line separators. | Names, emails, redaction keys and the audit log `action` filter reject C0 and C1 controls, line and paragraph separators and bidi overrides. | Send each field with each character class and expect 422. |
| Minor (final review) | Logout-all and password change deleted the `stale` marker instead of writing it. | They write the marker too. | Remove a member, run logout-all from their session in another tenant while a lookup is in flight, and check that the removed member's token gets 401. |
| Minor (final review) | One race test did not cover the cache fix. | Assertion added. | The race test now fails when the cache fix is disabled. |

### Verdict

Gate 4 (multi-tenancy enabled) passes: no critical finding, and no major finding is still open.

Tests at the end of the step: 616 passing, 93% branch coverage, ruff, ruff format check and strict mypy clean.

### Residual risks

- A principal cache lookup that stays in flight longer than the 5 s `stale` marker can still write the old state back.
- Logout-all and password change mark only the cache keys that exist when they run. A lookup in flight for a tenant with no key yet can cache the old `token_version` for up to 5 s, which stays within the few seconds the cache already allows.
- An invitation accepted just before its inviter is removed keeps its role, because the accept committed first.
- Tenant deletion only marks the tenant and revokes its sessions. The purge job and crypto-shredding arrive with the worker and `tenant_data_keys`.
- The provider list is a code constant until Phase 3 moves providers to configuration.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).

## Gate 3: execution traces

Date: 2026-12-07

### Scope

Roadmap step 9: the settings `master_key` and `master_key_id`, migration 0005 (`tenant_data_keys`, `executions` and `spans`, with forced RLS and column grants), the lazy per tenant data key service, the `/executions` endpoints, `/ingest`, the span merge rules, the totals recomputation, the agent statistics and the agent cap. Commits d0bf4a3 and 07ee464.

### Method

The step was built in two parts: first the foundation (settings, migration 0005, data key service), then the endpoints, ingestion, merge rules, totals and agent statistics.

In the first round, three reviewers worked in parallel with one lens each: ingestion and merge, encryption and redaction, and authorization and isolation. They confirmed 10 findings, 4 of them major. The fixer fixed 9, each with a regression test that failed on the old code. The fixer rejected the tenth, unbounded agent auto-registration, and the lead then decided it: auto-registration stays, and a tenant holds at most 1000 agents. A recheck disabled each fix and watched its test fail. It also found 4 new findings, all fixed.

The second round had three lenses: the fixes of the first round, gate 3 itself, and load. It reported 9 findings without grading them. 8 were fixed, each with a regression test seen failing on the old code. The ninth (the GIN index) was rejected as a performance matter, and the lead keeps the index until real volumes are measured.

The final gate ran ruff, the ruff format check, strict mypy and the full suite under coverage, then 19 mutants on a scratch copy, covering the second round fixes and the agent cap. 18 mutants were killed. The gate found 3 findings, one of them major. Each was fixed after a regression test failed on the old code. No finding of the step is critical.

### Findings

| Severity | Problem | Outcome |
| - | - | - |
| Major | Two concurrent ingest batches deadlocked, and one returned 500, which rolled back its whole batch. | Fixed. The first fix used advisory locks, and the recheck replaced them (see below). |
| Major | `/events` and `/trace` loaded and decrypted every span of an execution into one unbounded response. | Fixed. `/events` is paged (`limit` 1 to 20 with a cursor), and `/trace` returns the tree and per kind totals without payloads or attributes. |
| Major | Merged span attributes could grow past the 256 KiB field cap. | Fixed. A merge that would pass the cap keeps the stored attributes and adds `agentops.truncated`. |
| Major | A secret used as an object key in metadata or attributes was not redacted. | Fixed. Keys go through the detectors, and a finding rejects the request. |
| Minor | Crafted query values (NUL, a lone surrogate, NaN, an out of range cursor) gave 500 on `GET /executions`. | Fixed: 422. |
| Minor | `cost_source`, `provider` and `model` followed the kind of the event, not the stored kind. | Fixed. A switch to or from `llm_call` is rejected. |
| Minor | `agentops.start_missing` stayed set when the start was known, and `attempt` was never merged. | Fixed. The first event with a start time removes the marker, and the first `attempt` other than 1 wins. |
| Minor | The execution name, `agent_name`, the span name and `error.type` skipped redaction. | Fixed. They are rejected when a detector fires. |
| Minor | An ingest only key could read an execution summary by replaying its `trace_id`. | Fixed. A key without `read` gets only `id`, `trace_id` and `status`. |
| Minor | An ingest key could create unlimited agents through auto-registration. | Rejected by the fixer, then decided by the lead: auto-registration stays, and a tenant holds at most 1000 agents (409 `agent_limit`). |
| Major (recheck) | The advisory locks added against the deadlock exhausted the shared lock table with concurrent 500 item batches. | Fixed. The locks are gone, and a transaction that hits a deadlock (SQLSTATE 40P01) reruns, up to 3 attempts. |
| Major (recheck) | `/complete` still returned the full summary to an ingest only key. | Fixed: the same trimmed response. |
| Not graded (recheck) | A cost cursor with a huge negative exponent gave 500. | Fixed: 422. |
| Not graded (recheck) | Text holding the six characters `\u0000` was refused as NUL. | Fixed. Escaped backslashes are set aside before the NUL check. |
| Not graded (round 2) | The cap measured attributes as compact JSON, while the merge measured jsonb text, so 266000 bytes were stored against a 262144 byte cap. | Fixed. Attributes are capped again in jsonb spacing, so a stored value always fits. |
| Not graded (round 2) | A secret used as a key of JSON text in a name or an error type got past the plaintext check. | Fixed. JSON held in keys is decoded too, and the check covers the keys found inside its texts. |
| Not graded (round 2) | Validation errors echoed the unknown keys a client sent. | Fixed. The location of an unknown field stops at its parent, in HTTP errors and in batch rejections. |
| Not graded (round 2) | Span attributes were stored above the cap once the server markers were added. | Fixed with the first round 2 row: the cap runs after the markers are added. |
| Not graded (round 2) | Batches took the agent creation lock after row locks, so crossing batches that registered new agents deadlocked and returned 500. | Fixed. `/ingest` takes the agent lock before any row lock when a name of the batch is missing. |
| Not graded (round 2) | A batch queued on one execution reached the 10 s `statement_timeout` and got 500. | Fixed. Write transactions set `lock_timeout` to 5 s, and a longer wait answers 503 with `Retry-After: 1`. `/complete` now reruns on deadlock too. |
| Not graded (round 2) | A `cost_usd` of `0E-16384` failed the whole batch with 500. | Fixed. The cost is quantized to 6 decimals at validation. |
| Not graded (round 2) | A crafted `sort=cost_usd` cursor (`0E-999999999`, `0E+999999`) returned 500. | Fixed. The range is checked on the exact value, and the quantized value is bound. |
| Not graded (round 2) | The GIN index `executions_metadata` is never used under RLS. | Rejected: a performance matter, not a security one. Phase 2 keeps the index and accepts the scan until real volumes are measured. Marking `jsonb_contains` `LEAKPROOF` needs a superuser change in `deploy/`, requiring `from` and `to` changes documented behaviour, and a `SECURITY DEFINER` lookup changes the RLS model. |
| Major (final gate) | The jsonb cap measured floats as Python prints them, but Postgres prints them in fixed point (`1e-300` takes 302 characters), so span attributes were stored at 4082000 bytes, about 16 times the cap. `executions.metadata` was capped in compact JSON only and reached 286000 bytes with 22000 zero values. | Fixed. The size counts floats as Postgres prints them, and metadata is capped in jsonb spacing too. |
| Minor (final gate) | When attributes could not fit at all, truncation kept only `agentops.truncated` and dropped `agentops.start_missing` and `agentops.redactions`, a regression of round 2. | Fixed. The client attributes are capped to the field cap minus the size of the markers, then the markers are added. |
| Minor (final gate) | No test protected the decoding of JSON held in keys: a mutant that removed it survived. | Fixed. The test now sends a JSON key inside a JSON key, and the mutant fails. |

### Verdict

Gate 3 (execution traces persisted) passes: no critical finding, and no major finding is still open. The lead accepted the two points the review left open: the unused GIN index, and batches that register new agents for one tenant running one after another, since the SDK retries the 503 and a name is registered only once.

Tests at the end of the step: 918 passing, 94% coverage (99% on `modules/executions`, 100% on `security/data_keys.py` and `security/redaction/truncate.py`), ruff, ruff format check and strict mypy clean.

### Residual risks

- Redaction is heuristic. A secret in an unrecognised format inside a name, an error type, an object key or a metadata or attribute value is stored in plaintext and shown to every reader of the tenant.
- NUL is kept only inside encrypted payloads; `metadata` and `attributes` refuse it.
- A deadlock reruns the transaction up to 3 attempts, and a third deadlock in a row returns 500.
- Agent creation is serialised per tenant until commit, so a burst of batches that each register new names queues and can get 503 after 5 s. Nobody has measured it under real multi process load, and the 10 s timeout comes from the dev role settings.
- The metadata filter does not use its GIN index under RLS.
- `AGENTOPS_MASTER_KEY` and `AGENTOPS_MASTER_KEY_ID` are not wired into a deployed app yet, and key rotation is not implemented.
- The reviewers' load scripts were not rerun after round 2. The lock wait fix is covered by a deterministic lock test only.
- The float size function has no unit test of its own; two database tests cover it. Negative zero and very long mantissas are untested, but they can only shrink the stored text.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).
