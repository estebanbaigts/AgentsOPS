# Phase 2: Security review

This document covers the security gates reached in Phase 2. Gates 1, 2 and 4 are reviewed below. Gate 3 will be added here with the executions step.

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

## Gate 3

Gate 3 (execution traces persisted) is reviewed with the executions step, and its results will be added to this document.
