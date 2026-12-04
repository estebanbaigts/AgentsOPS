# Security model and threat model

Execution traces can contain prompts, model outputs, tool arguments, credentials pasted by mistake and business data, so AgentOps treats every trace payload as confidential. A passing test suite does not prove the system is secure. The residual risks are listed at the end of this document.

## Assets

| Asset | Sensitivity |
| - | - |
| Trace payloads (inputs, outputs, tool arguments, errors, stack traces) | High: confidential customer data |
| API keys, refresh tokens, passwords, invitation tokens | Critical |
| LLM provider credentials (used by the server-side runtime and the judge) | Critical |
| Master encryption key, JWT signing key, API key peppers | Critical |
| Tenant metadata, analytics aggregates | Medium: still confidential to the tenant |
| Audit log | Medium: integrity matters most |

## Actors and trust boundaries

1. Internet → Caddy: untrusted. TLS only, HTTP redirects to HTTPS, and security headers (HSTS in production, strict CSP, `X-Content-Type-Options`, `frame-ancestors 'none'`) are set at the edge.
2. Caddy → API: internal Docker network. `X-Forwarded-*` headers are trusted only from the proxy address.
3. API / worker → Postgres / Redis: internal network, password auth, and no ports published by the production compose file. Redis uses `requirepass`, and dangerous commands are renamed or disabled. For local SDK use, the dev compose file publishes the API on `127.0.0.1:8000` only.
4. SDK (customer host) → API: authenticated by API key. Payload content is untrusted, so it is validated, size-limited and redacted.
5. Worker → LLM providers: outbound egress to a fixed list of provider base URLs taken from server configuration. Tenants opt in per provider (`allowed_providers`, owner only, audited). `llm_judge` sends redacted payloads to the judge provider, and only when the tenant has allowed that provider.
6. Browser: never trusted for authorization. The UI hides actions for UX reasons only.

## Controls

### Authentication
- Passwords: Argon2id (`argon2-cffi`, at least m=19 MiB, t=2, p=1, tuned on the target hardware), rehashed automatically at login when the parameters change. Length from 12 to 128, checked against a common-password list. Hashing runs in a bounded executor, and when that executor is saturated the API returns 503 instead of allocating unbounded memory.
- Login throttling: a pre-auth per-IP bucket, a per-(email, IP) bucket and a global per-email slowdown, all checked before any Argon2 work. There is no hard lockout, so a third party cannot lock someone out of their account. Unknown emails and wrong passwords get identical responses and similar timing (a dummy hash is verified).
- Access token: JWT HS256 signed with `AGENTOPS_JWT_SECRET` (≥ 32 bytes, or startup fails), valid for 15 min. Claims are `sub`, `tid`, `tv` (token_version), `jti`, `exp` and `iat`, with no role. On each request the auth dependency loads `users.is_active`, `token_version` and `memberships.role` for `(sub, tid)` through a Redis cache that lasts a few seconds and is invalidated on change. A missing membership or a deactivated user gets 401.
- Refresh token: 256-bit random, stored as a SHA-256 hash, 14-day lifetime, single use. Rotation runs under `SELECT ... FOR UPDATE` on the token row. Refresh requires a live membership and an active user, and revokes the family if either is missing. Presenting a rotated token revokes the whole family and writes an audit event. The one exception is the immediately previous token within 30 s (concurrent tabs or a retried request), which gets 409 without revocation.
- Session invalidation: logout revokes one family; logout-all and password change bump `token_version` and revoke all families; member removal revokes that tenant's families.
- API keys: `aok_<prefix>_<secret>`, where `prefix` is `[a-z0-9]{8}` and `secret` is 64 hex chars (256 bits). Parsing uses `split('_', 2)` with strict validation. Keys are stored as `HMAC-SHA256(pepper[pepper_version], prefix || secret)` and compared in constant time. A slow hash adds nothing for 256-bit random secrets, and because the pepper lives on the server, a database dump alone cannot verify guesses. Peppers are versioned: during rotation the previous pepper is still accepted, and the key is rehashed on its next use. The full key is shown once. Keys support expiry, revocation, scopes (`ingest`, `read`) and `last_used_at` (written at most once per minute).
- Invitations: a membership is created only through an invitation token. The token is 256-bit, hashed at rest, single use, expires after 7 days and is bound to the invited email. Creating an invitation returns the same response whether or not the email has an account. This stops anyone from attaching users without their consent, and it prevents account pre-hijacking, because an attacker who registered the victim's email never receives the token.

### Authorization
- RBAC: `viewer` (read), `member` (+ agents, executions, workflows, evaluations), `admin` (+ keys, invitations, members ≤ own role, alert rules, retention and redaction settings), `owner` (+ owner management, ownership transfer, allowed providers, quotas, tenant deletion). FastAPI dependencies enforce it. One test enumerates every route and fails if a route declares no permission. A second test runs the matrix of caller role × target role × new role for member management.
- Tenant isolation has three layers:
  1. The tenant comes only from the credential, never from client input.
  2. Services always filter by `tenant_id`.
  3. PostgreSQL RLS (next section).
- Cross-tenant or unknown IDs return 404, so responses reveal nothing about existence. Clients never choose primary keys. Their `trace_id` / `span_id` values are unique only inside their own tenant, so two tenants cannot collide.

### Database roles and row-level security
- `agentops_app` handles all tenant data. It is subject to `FORCE ROW LEVEL SECURITY`, and its policies use `NULLIF(current_setting('app.tenant_id', true), '')::uuid`, so a session without a tenant sees zero rows. A SQLAlchemy `after_begin` hook sets the tenant with `set_config('app.tenant_id', :tid, true)` (bound parameter, transaction-local), so every transaction is scoped, including the second transaction of a service that commits twice. Pool connections run `RESET ALL` when they return to the pool; `DISCARD ALL` would break asyncpg's prepared statement cache. A Semgrep rule forbids session-level `SET app.`.
- `agentops_auth` handles the lookups that must happen before a tenant is known: API key by prefix, refresh token by hash, a user's memberships at login and on tenant switch, revoking a user's families, invitation lookup, pre-tenant audit inserts, and the list of tenant IDs for worker jobs. It is `BYPASSRLS`, but its grants cover only the identity tables, `INSERT` on `audit_logs`, and four non-sensitive `tenants` columns. It cannot read traces, payloads, keys or analytics. It has its own small connection pool and is called only from `security/` and the worker scheduler.
- `agentops_migrator` owns all objects and bypasses RLS (`BYPASSRLS`), because operator jobs and test setup work across tenants. The API and the worker never use it.
- `agentops_app` cannot read `users.password_hash` (column grants) and can only `SELECT` `model_prices`.
- Worker jobs that span tenants (alert evaluation, retention, reapers) list tenant IDs through `agentops_auth`, then process each tenant in its own `agentops_app` transaction.
- Limit: RLS protects against a forgotten tenant filter but not against SQL injection, because injected SQL can call `set_config` itself. Parameterised queries are the only defence against SQL injection (SQLAlchemy Core/ORM, with dynamic sort and filter fields taken from enums).

### Sensitive data redaction
Redaction runs in `security/redaction` before truncation, encryption, persistence and logging. Any JSON-like value goes through this pipeline:
1. Structured field classification. Each key is normalised (`apiKey`, `api-key` and `API_KEY` all become `api_key`) and split into segments on `_ . -`. A key is sensitive when its segment sequence matches a denylist entry (`password`, `passwd`, `secret`, `token`, `access_token`, `refresh_token`, `id_token`, `api_key`, `apikey`, `authorization`, `cookie`, `set_cookie`, `private_key`, `client_secret`, `iban`, `card_number`, `cvv`, `ssn`, `passport`, …). Matching uses whole segments only, so `token` matches while `input_tokens` and `token_count` do not. A built-in allowlist that tenants cannot remove (`gen_ai.usage.*`, `*_tokens`, `max_tokens`) protects token metrics. The value of a sensitive key becomes `"[REDACTED:<class>]"` whatever its content. Tenants can add key names to both the denylist and the allowlist; the allowlist skips only this step.
2. Validated detectors run on every string value. They cover known credential formats (OpenAI `sk-`, Anthropic `sk-ant-`, GitHub `ghp_`/`gho_`/`github_pat_`, AWS `AKIA`/`ASIA`, Slack `xox?-`, Stripe `sk_live_`/`rk_live_`, Google `AIza`, AgentOps `aok_`), JWTs (an `eyJ` header that decodes to JSON), `Bearer <token>` in text, and PEM private keys (matched on the `BEGIN` header alone, so a truncated block is still removed). IBANs are confirmed with the ISO 13616 mod-97 checksum and card numbers with Luhn. High-entropy strings next to secret-like words are also caught. Thanks to the checksums, false positives stay low enough to leave these detectors on by default.
3. Configurable detectors for email addresses and phone numbers, off by default and toggled per tenant.
4. Limits on depth and total size. Strings that parse as JSON are redacted recursively.

The redactor returns counts per class, stored as `agentops.redactions` in the span attributes, so users can see that something was removed without seeing what it was. Redaction covers LLM inputs and outputs, tool arguments and results, execution input, output and metadata, exception messages and stack traces, span attributes, alert notification payloads, and log records.

### Encryption at rest
- Key hierarchy: the master key (`AGENTOPS_MASTER_KEY`, 256-bit, with an ID) wraps per-tenant data keys (DEKs) in `tenant_data_keys`, using AES-256-GCM with AAD `(tenant_id, version, master_key_id)`.
- Per-value subkeys: every encrypted value is encrypted with `HKDF-SHA256(DEK, info = table ‖ column ‖ row_id)` as its key and a random 96-bit nonce. Each subkey encrypts a handful of values at most, so the GCM limit of 2^32 random nonces per key is never reached, whatever the tenant's volume.
- AAD: length-prefixed `(format_version, tenant_id, table, column, row_id, dek_version)`. A ciphertext moved to another tenant, table, column or row fails to decrypt.
- Blob header: `format_version ‖ dek_version ‖ nonce ‖ ciphertext+tag`. Decryption picks the DEK by its version.
- Rotation: new DEK versions are created on a schedule (every 90 days by default), and old versions stay available for decryption. Master key rotation re-wraps every DEK (operator CLI). An optional job re-encrypts old data under the current DEK.
- Deletion is covered in [database-schema.md](database-schema.md#retention-and-deletion), including the WAL and backup caveat.
- Volume and backup encryption are the deployer's responsibility, as the deployment guide documents.

### Encryption in transit
Caddy terminates TLS, with automatic certificates in production and its internal CA locally. The SDK refuses plain HTTP except to loopback hosts. Postgres and Redis traffic stays on the internal Docker network, and `sslmode=verify-full` is supported for managed databases.

### Abuse protection
- Rate limiting (Redis sliding window) applies pre-auth per IP, then per API key and per user, with stricter buckets on auth endpoints. 429 responses carry `Retry-After`.
- Size limits: 1 MiB per body, 500 items per ingestion batch, a JSON depth limit, and a 256 KiB field cap applied after redaction.
- Shared resources are protected by `statement_timeout`, per-tenant concurrency limits on analytics, bounded analytics ranges, and runtime quotas (concurrent runs, tokens per day, cost per day).
- Celery messages carry only IDs, while payloads stay redacted and encrypted in Postgres. The result backend is disabled, the serialiser accepts JSON only, and task arguments are hidden from logs.
- The frontend relies on React escaping, never uses `dangerouslySetInnerHTML` for trace content, sets a strict CSP, and renders JSON payloads as text.

### Logging and audit
- Logs are structlog JSON. All stdlib loggers (uvicorn, celery, httpx, sqlalchemy) are routed through structlog's `ProcessorFormatter`, with the processor order `… → redaction → JSONRenderer`. A middleware log without query values replaces Uvicorn's access log. SQLAlchemy engines use `hide_parameters=True`. The `Authorization` header, cookies and request bodies are never logged.
- Audit events: register, login success and failure, refresh reuse detected, logout and logout-all, password change, invitation create, accept and revoke, member and role changes, ownership transfer, API key create and revoke, tenant settings changes (retention, redaction, providers, quotas), execution and tenant deletion, retention runs, demo seeding. At runtime the audit table is insert-only.

### Infrastructure and supply chain
- Containers run as non-root with `no-new-privileges`, all capabilities dropped, and a read-only root filesystem where practical.
- Base images are pinned by digest. Python dependencies are hash-locked with `uv.lock`, and npm uses a lockfile.
- CI runs `pip-audit`, `npm audit`, Bandit and Semgrep, and Dependabot is configured.
- Secrets come only from the environment or Docker secrets. `.env.example` holds placeholders, and `.env` is git-ignored. In production mode the app refuses to start when a secret is a default, too short or missing.
- GitHub Actions use least-privilege `permissions:` and pinned action SHAs, and never print secrets.

## STRIDE summary

| Threat | Example | Control |
| - | - | - |
| Spoofing | Stolen API key | Scopes, revocation, expiry, rate limits, `last_used_at`, audit |
| Spoofing | Stolen refresh token | Rotation with reuse detection revokes the family |
| Spoofing | Account pre-hijacking | Invitation tokens bound to email, shared out of band |
| Tampering | Ciphertext swapped between rows or tenants | AEAD with row-bound AAD |
| Tampering | SDK sends a forged tenant or origin | Tenant comes from the key; origin is set by the server |
| Repudiation | "I didn't revoke that key" | Insert-only audit log |
| Information disclosure | IDOR on `/executions/{id}` | RLS, service filter, 404 |
| Information disclosure | Secrets in prompts | Redaction before persistence, encryption at rest |
| Information disclosure | Secrets in logs or errors | Log redaction, validation errors stripped of input, `hide_parameters` |
| Information disclosure | Payloads sent to a judge LLM | Tenant opt-in per provider, redacted input |
| Denial of service | Login floods, huge batches, heavy analytics | Pre-auth limits, bounded hashing, size caps, statement timeouts, quotas |
| Elevation of privilege | Admin demotes an owner | Role ≤ caller rules; owner rows changed only by owners |
| Elevation of privilege | Removed member keeps access | Role loaded per request; refresh requires membership |

## Security review gates

Each phase has one review document in `docs/reviews/`. It covers the gates reached in that phase and their targeted tests:

1. Authentication complete (Phase 2)
2. API keys introduced (Phase 2)
3. Execution traces persisted: redaction and encryption (Phase 2)
4. Multi-tenancy enabled: RLS and isolation tests (Phase 2)
5. External LLM integrations (Phase 3)
6. Production deployment (Phase 7), including an OWASP ZAP baseline scan against the running stack

A critical finding blocks the phase.

## Known limitations and residual risks

- Redaction is heuristic. A secret in an unrecognised format inside free text can still be stored (encrypted). Users should not send secrets to their agents.
- The master key lives in the process environment, so a compromised API or worker host can decrypt data. KMS integration is future work.
- Members with the `viewer` role see decrypted payloads, because there are no field-level permissions yet.
- When Redis is unavailable, rate limiting fails closed on auth endpoints and open on ingestion, to avoid dropping telemetry.
- SDK-side redaction runs in the customer's process, and the server cannot enforce it.
- Registration reveals whether an email already has an account (409). Rate limits mitigate this; the fix (email verification) needs email infrastructure.
- Deleted data can persist in WAL and backups until they expire.
- The content being evaluated can influence model-based evaluation scores.
