# Phase 2: Security review

This document covers the security gates reached in Phase 2. Gates 1 and 2 are reviewed below. Gates 3 and 4 will be added here later in Phase 2.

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
- Revoking a removed member's refresh families, flagging their API keys, and invitations arrive with the tenancy step (step 7), along with the member endpoints.
- CORS is not configured yet (frontend phase), and the CSRF defence of `/auth/refresh` relies on it.
- The dev `.env` only holds the database and Redis passwords. The tests generate their own JWT secret and peppers, so running the API locally needs those settings, which come with the run setup.

The full list is in [security-model.md § Known limitations and residual risks](../security-model.md#known-limitations-and-residual-risks).

## Gates 3 and 4

Gate 3 (execution traces persisted) and gate 4 (multi-tenancy enabled) are reviewed later in Phase 2, with the tenancy and executions steps. Their results will be added to this document.
