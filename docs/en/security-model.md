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
- Passwords: Argon2id (`argon2-cffi`, at least m=19 MiB, t=2, p=1, tuned on the target hardware), rehashed automatically at login when the parameters change. Length from 12 to 128, checked against a common-password list. Hashing runs in a bounded executor, and when that executor is saturated the API returns 503 with `Retry-After` instead of allocating unbounded memory.
- Login throttling: 30 attempts per minute per IP, 10 per 15 min per (email, IP) and 50 per 15 min per email across all IPs. The three buckets are checked together before any Argon2 work, and one Lua script records the attempt in all of them or in none, so an attempt rejected by one bucket does not use up the others. IPv6 clients are keyed per /64 and IPv4-mapped addresses as IPv4, so a client cannot get fresh buckets by rotating addresses inside its own /64. Redis keys never contain an email, only the SHA-256 of the normalised email. There is no hard lockout, so a third party cannot lock someone out of their account. Unknown emails, wrong passwords, inactive users and a `tenant_id` the user is not a member of get the same 401 `invalid_credentials` and similar timing (a dummy hash is verified).
- Access token: JWT HS256 signed with `AGENTOPS_JWT_SECRET` (≥ 32 bytes, or startup fails), valid for 15 min. Claims are `sub`, `tid`, `tv` (token_version), `jti`, `exp` and `iat`, with no role. On each request the auth dependency loads `users.is_active`, `token_version` and `memberships.role` for `(sub, tid)`. A Redis cache keeps `(token_version, role)` per user and tenant for 5 s, caches a negative result as well, and falls back to the database when Redis is down. The cache is filled with `SET NX`. Member removal, role change, ownership transfer, invitation accept, tenant deletion, logout-all and password change replace the entry with a `stale` marker for 5 s, and a lookup that finds the marker reads the database without caching the result. A request already in flight therefore cannot write a removed membership back into the cache. A missing membership or a deactivated user gets 401.
- Refresh token: 256-bit random, stored as a SHA-256 hash, 14-day lifetime, single use. Refresh first locks the user row (`SELECT ... FOR NO KEY UPDATE`), then rotates the token. Refresh requires a live membership and an active user, and revokes the family if either is missing. Presenting a rotated token revokes the whole family and writes an audit event. The one exception is the immediately previous token within 30 s (concurrent tabs or a retried request), which gets 409 without revocation.
- Session invalidation: logout revokes one family; logout-all and password change bump `token_version` and revoke all families; switch-tenant revokes the current family; member removal revokes that tenant's families; tenant deletion revokes every family of the tenant. Every revocation for a user takes the same user row lock as refresh before it touches refresh tokens, so it also catches a refresh already in flight. Tenant deletion skips that lock, because a refresh that slips past it fails on the deleted tenant anyway. Password change returns a new token pair, so the caller stays signed in. Login's final write succeeds only if `token_version` did not change during the Argon2 work, so a login with the old password loses to a concurrent password change.
- API keys: `aok_<prefix>_<secret>`, where `prefix` is `[a-z0-9]{8}` and `secret` is 64 hex chars (256 bits). Parsing uses `split('_', 2)` with strict validation. Keys are stored as `HMAC-SHA256(pepper[pepper_version], prefix || ':' || secret)` and compared in constant time. A slow hash adds nothing for 256-bit random secrets, and because the pepper lives on the server, a database dump alone cannot verify guesses. Peppers are versioned: during rotation the previous pepper is still accepted, and the key is rehashed on its next use. The full key is shown once. Keys support expiry, revocation, scopes (`ingest`, `read`) and `last_used_at` (written at most once per minute). Every `/auth` route refuses an `aok_` bearer with 403, public routes included.
- Invitations: a membership is created only through an invitation token. The token is 256-bit, hashed at rest, single use, expires after 7 days and is bound to the invited email. Creating an invitation returns the same response whether or not the email has an account. This stops anyone from attaching users without their consent, and it prevents account pre-hijacking, because an attacker who registered the victim's email never receives the token. An admin invites at most to their own role and never as owner. An unknown, revoked, expired or accepted token, an email mismatch (compared case insensitively) and a deleted tenant all get the same 404 `invitation_invalid` on accept, so a token reveals nothing about its invitation. API keys cannot accept an invitation. Accepting creates the membership through the auth role and does not switch tenant. Removing a member revokes all their pending invitations, and demoting one revokes their pending invitations whose role is above the new role, so a demoted or removed admin cannot get a seat back through an address they control. Creation is limited to 100 per hour per tenant and accept to 10 per 15 min per user.

### Authorization
- RBAC: `viewer` (read), `member` (+ agents, executions, workflows, evaluations), `admin` (+ keys, invitations, members ≤ own role, alert rules, retention and redaction settings), `owner` (+ owner management, ownership transfer, allowed providers, quotas, tenant deletion). FastAPI dependencies enforce it. The target's current role and the new role must both be ≤ the caller's role, so only owners change or remove an owner row or grant owner, and the last owner can be neither demoted nor removed (409 `last_owner`).
- Every membership change, ownership transfer, settings change, tenant deletion and invitation creation locks the tenant row (`SELECT ... FOR NO KEY UPDATE`) and reads the caller's role again under that lock. Concurrent demotions therefore never leave the tenant without an owner, and a caller demoted or removed while the request waited gets 403.
- `tests/test_route_permissions.py` lists every route. It fails if a route has no `Authorize` dependency (outside an explicit public list: `healthz`, `readyz`, register, login, refresh, the OpenAPI document and the docs), if a route has two, or if a route's `(min_role, scope)` differs from a pinned table, so an accidental downgrade fails too. WebSocket routes and mounted sub applications fail closed. A role matrix test runs caller role × target role × new role for `PATCH /tenant/members/{user_id}` and caller role × target role for `DELETE`.
- The `/agents` mutations answer 403 to API keys, whatever their scopes. The one way a key creates an agent is SDK auto-registration: `POST /executions` or an `/ingest` execution item that names an unknown `agent_name`. A key never changes an agent.
- A tenant holds at most 1000 agents, through `/agents` and auto-registration alike, so an `ingest` key cannot create agents without bound. A new agent past the cap gets 409 `agent_limit` (rejection code `agent_limit` in a batch), and reusing an existing name is never refused. Agent creation takes a transaction advisory lock keyed on the tenant, inserts, then counts in the same transaction, so concurrent creates stop at exactly 1000.
- Creating a workflow version needs a member and answers 403 to API keys. Viewers and `read` keys read versions. A tenant holds at most 10000 versions (409 `workflow_limit`). Creation takes a transaction advisory lock keyed on the tenant, then counts and numbers the version under it, so concurrent creates of one name get 1 and 2 and the cap holds.
- A `trace_id` is not a secret, so a write must not let a key read an execution: an API key without the `read` scope gets only `id`, `trace_id` and `status` from a replayed `POST /executions` and from `/complete`. Cancel needs a member and refuses API keys, and deleting an execution needs an admin.
- Tenant isolation has three layers:
  1. The tenant comes only from the credential, never from client input.
  2. Services always filter by `tenant_id`.
  3. PostgreSQL RLS (next section).
- Cross-tenant or unknown IDs return 404, so responses reveal nothing about existence. Clients never choose primary keys. Their `trace_id` / `span_id` values are unique only inside their own tenant, so two tenants cannot collide.

### Database roles and row-level security
- `agentops_app` handles all tenant data. It is subject to `FORCE ROW LEVEL SECURITY`, and its policies use `NULLIF(current_setting('app.tenant_id', true), '')::uuid`, so a session without a tenant sees zero rows. A SQLAlchemy `after_begin` hook sets the tenant with `set_config('app.tenant_id', :tid, true)` (bound parameter, transaction-local), so every transaction is scoped, including the second transaction of a service that commits twice. Pool connections run `RESET ALL` when they return to the pool; `DISCARD ALL` would break asyncpg's prepared statement cache. A Semgrep rule forbids session-level `SET app.`.
- `agentops_auth` handles the lookups that must happen before a tenant is known: API key by prefix, refresh token by hash, a user's memberships at login and on tenant switch, revoking a user's families, invitation lookup, pre-tenant audit inserts, and the list of tenant IDs for worker jobs. It is `BYPASSRLS`, but its grants cover only the identity tables, `INSERT` on `audit_logs`, and on `tenants` `SELECT (id, name, slug, is_demo, retention_days, deleted_at)` and `INSERT (id, name, slug)`, because registration creates the tenant before any tenant scope exists and `/auth/me` lists membership names. `refresh_tokens` has forced RLS and no policy at all, so only this role can read it. It cannot read traces, payloads, data encryption keys or analytics. It has its own small connection pool and is called only from `security/` and the worker scheduler.
- `agentops_migrator` owns all objects and bypasses RLS (`BYPASSRLS`), because operator jobs and test setup work across tenants. The API and the worker never use it.
- `agentops_app` cannot read `users.password_hash` (column grants) and can only `SELECT` `model_prices`.
- Worker jobs that span tenants (alert evaluation, retention, reapers) list tenant IDs through `agentops_auth`, then process each tenant in its own `agentops_app` transaction. The abandoned execution reaper (Phase 3 step 4) works this way, with one transaction per batch of at most 500 executions.
- Limit: RLS protects against a forgotten tenant filter but not against SQL injection, because injected SQL can call `set_config` itself. Parameterised queries are the only defence against SQL injection (SQLAlchemy Core/ORM, with dynamic sort and filter fields taken from enums).

### Sensitive data redaction
Redaction runs in `security/redaction` before truncation, encryption, persistence and logging. Any JSON-like value goes through this pipeline:
1. Structured field classification. Each key is normalised (`apiKey`, `api-key` and `API_KEY` all become `api_key`) and split into segments on `_ . -`. A key is sensitive when its segment sequence matches a denylist entry (`password`, `passwd`, `secret`, `token`, `access_token`, `refresh_token`, `id_token`, `api_key`, `apikey`, `authorization`, `cookie`, `set_cookie`, `private_key`, `client_secret`, `iban`, `card_number`, `cvv`, `ssn`, `passport`, …). Matching uses whole segments only, so `token` matches while `input_tokens` and `token_count` do not. A built-in allowlist that tenants cannot remove (`gen_ai.usage.*`, `*_tokens`, `max_tokens`) protects token metrics. The value of a sensitive key becomes `"[REDACTED:<class>]"` whatever its content. Tenants can add key names to both the denylist and the allowlist; the allowlist skips only this step.
2. Validated detectors run on every string value. They cover known credential formats (OpenAI `sk-`, Anthropic `sk-ant-`, GitHub `ghp_`/`gho_`/`github_pat_`, AWS `AKIA`/`ASIA`, Slack `xox?-`, Stripe `sk_live_`/`rk_live_`, Google `AIza`, AgentOps `aok_`), JWTs (an `eyJ` header that decodes to JSON), `Bearer <token>` in text, and PEM private keys (matched on the `BEGIN` header alone, so a truncated block is still removed). IBANs are confirmed with the ISO 13616 mod-97 checksum and card numbers with Luhn. High-entropy strings next to secret-like words are also caught. Thanks to the checksums, false positives stay low enough to leave these detectors on by default.
3. Configurable detectors for email addresses and phone numbers, off by default and toggled per tenant.
4. Limits on depth and total size. Strings that parse as JSON are redacted recursively.

The redactor returns counts per class, stored as `agentops.redactions` in the span attributes, so users can see that something was removed without seeing what it was. Redaction covers LLM inputs and outputs, tool arguments and results, execution input, output and metadata, exception messages and stack traces, span attributes, alert notification payloads, and log records.

### SDK client side
The Python SDK in `sdk/` runs in the customer's process, so the server treats everything it sends as untrusted and redacts it again. Its own controls keep secrets from leaving the process and keep its items within what the server accepts (details in [sdk-design.md](sdk-design.md)):
- Redaction. With `redact=True`, the default, every input, output, metadata and attribute value, error message, stack trace, and trace, span and event name goes through a vendored copy of the server's default rules before it is queued: the key denylist and the credential detectors, with JSON held in strings redacted recursively. Redaction runs before the 256 KiB cap, and a long `repr` is redacted before it is cut to 1000 chars, so a secret cut in half cannot slip past the detectors. NamedTuples, dataclasses, `SimpleNamespace` and pydantic models are turned into dicts first, so key redaction sees their fields. A dict key that holds a secret becomes the redaction marker, since the server refuses a secret in a key. `backend/tests/sdk_contract/test_redaction_parity.py` compares the vendored rules and constants with the server's and runs the server's redaction cases through both.
- API key. It comes from the `api_key` argument or `AGENTOPS_API_KEY` and must match `aok_<prefix>_<secret>`. A missing or malformed key disables the client with one WARNING that never shows the value. The key is stored only on an enabled client and never appears in `repr`, `str` or logs. It travels only in the `Authorization: Bearer` header of `POST /api/v1/ingest`.
- Endpoint guard. The client is disabled with one ERROR when the endpoint holds a space or a control character (checked before `urlsplit`, which drops tab, CR and LF silently), does not parse, is not `http` or `https` with a host, holds credentials, or contains `?` or `#` (even a bare one, which would swallow the appended `/api/v1/ingest` path). Plain `http://` is refused unless the host is exactly `localhost`, `127.0.0.1` or `::1`, or `allow_insecure=True` is set, which logs one WARNING. `client.endpoint` is set only once the endpoint is accepted, so credentials in a refused endpoint never reach `repr` or the attribute.
- Never raising. SDK failures log one WARNING per kind, never the payload, and skip the operation. Serialisation has a node budget (200000), a depth limit (32) and a per node fallback to `repr`, so hostile or huge values cannot hang or crash the host. User exceptions are re-raised unchanged.
- Transport. The sending thread follows no redirects, so the key never reaches another host, and a 3xx drops the batch. It verifies TLS certificates by default (`verify=True`, the certifi bundle, `SSL_CERT_FILE` or `SSL_CERT_DIR`), or against a CA bundle given as a path. It reads at most 64 KiB of a response and never decodes a compressed one: it asks for `Accept-Encoding: identity` and drops a reply that ignores it. Each request has a total deadline of three times `request_timeout`, so a server that drips bytes cannot hold the thread. A 401 or 403 stops sending for the client's lifetime with one ERROR. Logs carry the exception type name only, never its message, since httpx messages can quote the request.
- Proxies. The proxy comes from `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` (or from the system proxy settings on macOS and Windows when no proxy variable is set), read once when the client is built, and applies to `https://` endpoints only. A plain `http://` request never goes through a proxy, because the proxy would read the key in clear.

### Execution traces
Every value an execution, span or completion carries goes through these steps, in this order:
1. Schema validation: types, ranges and printable names.
2. Plaintext checks. Execution names, agent names, span names, error types and the object keys of metadata and attributes are stored in plaintext, so the redaction engine runs over them, keys of JSON held in those strings included, at any depth. Any finding rejects the request or the item with 422 (`validation` in a batch), and the secret reaches no plaintext column and no audit row.
3. Redaction of the full value (`input`, `output`, `metadata`, `attributes`, `error.message`, `error.stack`) with the tenant's settings. Client attribute keys that start with `agentops.` are dropped, so a client cannot forge the server markers.
4. A JSON check that refuses NaN, Infinity and lone surrogates.
5. Truncation to 256 KiB. `metadata` and `attributes` are measured in the text jsonb stores, floats printed in fixed point included, and span attributes keep room for the server markers, which are added after the cap.
6. NUL is refused in `metadata` and `attributes`, because jsonb rejects it. It is kept only inside encrypted payloads.
7. Encryption of the payloads (`input`, `output`, error message, stack trace). A span's payloads are encrypted after its upsert, because each blob is bound to the id of its row.
8. Write.

### Agent configuration
An agent's `config` is stored as plain jsonb and shown to every reader of the tenant, viewers and `read` keys included, so it is checked on write and rejected instead of redacted:
- It is a JSON object of at most 16 KiB (compact UTF-8 JSON) with a nesting depth of at most 8. Keys are 1 to 64 printable characters, strings must not contain NUL, and NaN and Infinity are refused.
- A key or string that contains `://` or starts with `www.` gets 422 `config_url`.
- The redaction engine runs with the tenant's redaction settings, on values and on object keys, and any finding gets 422 `config_secret`.
- Strings that hold JSON (an object, an array or a string literal) are decoded and checked too, so escaped URLs and secrets are caught. JSON inside a string must not repeat a key (422), because a repeated key would hide an earlier value from the checks.
- Errors never echo the rejected value.

### Workflow definitions
A workflow definition is stored as plain jsonb and returned to every reader of the tenant, viewers and `read` keys included. Since step 5b, its prompts also go to the providers when a run reaches the step. It is checked once, when the version is created, and rejected instead of redacted:
- Every object refuses unknown fields and types are strict, so no field can carry a base URL or a credential. Provider base URLs and keys stay in the server configuration. A URL written inside a prompt or a tool arg is accepted, since no v1 tool uses the network.
- `provider` must be in the tenant's `allowed_providers` (422 `provider_not_allowed`), with the OpenAI compatible provider under `openai`, as in `resolve`.
- References are static. Templates use `string.Template` with dotted names and no expressions, every name must resolve to a declared input or to the `output` of an earlier step, a path segment never starts with `_`, and branches only jump forward. A definition therefore cannot name a dunder attribute or loop.
- The redaction engine runs with the tenant's settings on every string and every key, and on the keys of JSON held in a string, as ingestion does for names. Any finding gets 422 `definition_secret`, whose `detail` gives the field path only.
- The raw JSON is at most 65536 bytes, checked before parsing. Postgres measures the stored jsonb text against the same cap before the insert, and a CHECK on the table repeats it.
- Errors never echo the value. A bad step type, a bad `properties` map and a bad `args` map get fixed messages that name no client key, and each map gives one error, so a small request cannot produce a huge error response. `retry.on` holds at most 3 entries for the same reason.
- Versions are immutable: `agentops_app` has `SELECT` and `INSERT` only on `workflows`, under forced RLS.

### Workflow runs
A run spends the server's provider keys on a tenant's behalf, and moves tenant input through the queue, the providers and the database. Its controls (details in [architecture.md](architecture.md#runs)):
- Only users with the member role or above start runs. API keys get 403, whatever their scopes. Starting a run writes no audit row: the execution row is the record.
- The Celery message carries the tenant id and the execution id, nothing else. The input stays encrypted in Postgres, and the runner decrypts it in the worker.
- The input is checked against the workflow's `input_schema` before anything is stored, and 422 messages name the path, never the value or an unknown property's name. It is redacted with the tenant's settings, refused with 422 when redaction would truncate it, and encrypted.
- Everything a run writes goes through redaction then encryption, as ingestion does: the rendered prompts and tool args, each step's output, and the execution's output. A FAILED run stores the fixed text `Workflow run failed: <error_type>`, or a reference path from the definition, never provider text. The runner's log lines carry the execution id and the error class only.
- The provider allowlist applies at run time too. Before each llm attempt the runner reads `allowed_providers` again and resolves the provider, so a provider an owner removed fails the run with `provider_not_allowed`, and an allowed provider with no server key with `provider_not_configured`.
- Quotas cap the spend per tenant: concurrent runs, tokens per day and cost per day (defaults 5, 1000000 and 10 USD). `POST /workflows/{id}/runs` checks them under a per tenant advisory lock, so concurrent requests cannot both take the last slot, and the runner checks the daily quotas again at the start and before every llm attempt. `DELETE /executions/{id}` answers 409 `counted_in_quota` for a runtime execution counted in today's window, so an admin cannot reset a cap set by an owner.
- Time is bounded at three levels: each attempt has a step timeout, the whole run has `deadline_s` through `asyncio.timeout`, and a retry delay that would pass the deadline fails the run at once. Behind them, the Celery `time_limit` (`deadline_s + 30`) and the runtime reaper (RUNNING `deadline_s + 60` s after the start) are backstops. A PENDING run that no worker starts within 1 h fails as `not_started`, so resends stay bounded at about 12 messages.
- A rendered template is at most 65536 characters, so a definition cannot grow its outputs step after step into huge prompts.
- A deleted tenant's runs stop: the claim and every status read require `tenants.deleted_at IS NULL`, so a queued or redelivered message makes no provider call after `DELETE /tenant`.
- The v1 tools do no I/O, so a run reaches the network only through the configured providers.

### Encryption at rest
- Key hierarchy: the master key (`AGENTOPS_MASTER_KEY`, base64 of exactly 32 bytes, and its ID `AGENTOPS_MASTER_KEY_ID`, 1 to 64 printable characters) wraps per-tenant data keys (DEKs) in `tenant_data_keys`, using AES-256-GCM with AAD `(tenant_id, version, master_key_id)`. Each row stores the `master_key_id` that wrapped it, and unwrapping uses that row value in the AAD.
- Lazy DEK: a tenant gets its first DEK on its first write through the execution routes, as version 1. When two first writes race, the insert of the loser does nothing and both read back the winner's key. Reads never create a key.
- No cache: every request reads the tenant's wrapped DEKs through RLS and unwraps them when it needs one, so deleting a tenant's rows (crypto-shredding) takes effect at once.
- Encrypted columns: `executions.input_enc`, `output_enc` and `error_message_enc`, and `spans.input_enc`, `output_enc`, `error_message_enc` and `stack_trace_enc`. Encryption uses the current DEK, the highest version not retired.
- Per-value subkeys: every encrypted value is encrypted with `HKDF-SHA256(DEK, info = table ‖ column ‖ row_id)` as its key and a random 96-bit nonce. Each subkey encrypts a handful of values at most, so the GCM limit of 2^32 random nonces per key is never reached, whatever the tenant's volume.
- AAD: length-prefixed `(format_version, tenant_id, table, column, row_id, dek_version)`. A ciphertext moved to another tenant, table, column or row fails to decrypt.
- Blob header: `format_version ‖ dek_version ‖ nonce ‖ ciphertext+tag`. Decryption reads the DEK version from the header and unwraps that version.
- Rotation (not implemented yet): new DEK versions are created on a schedule (every 90 days by default), and old versions stay available for decryption. Master key rotation re-wraps every DEK (operator CLI). An optional job re-encrypts old data under the current DEK. Until then the server loads one master key, so it can only unwrap the rows that this key wrapped.
- Deletion is covered in [database-schema.md](database-schema.md#retention-and-deletion), including the WAL and backup caveat.
- Volume and backup encryption are the deployer's responsibility, as the deployment guide documents.

### Encryption in transit
Caddy terminates TLS, with automatic certificates in production and its internal CA locally. The SDK refuses plain HTTP except to loopback hosts, unless `allow_insecure=True` is set (see [SDK client side](#sdk-client-side)). Postgres and Redis traffic stays on the internal Docker network, and `sslmode=verify-full` is supported for managed databases.

### LLM providers
The provider layer (`modules/llm`, see [architecture.md](architecture.md#llm-providers)) holds the server's provider keys and sends tenant prompts outside the network. Its controls:
- Credentials and base URLs are server side only. They come from the `AGENTOPS_*` settings, never from a tenant. Tenant input (model, prompts, `max_tokens`, `temperature`) reaches the JSON body only, never the URL or the headers.
- A step names a provider, and `resolve` checks the tenant's `allowed_providers` before the server configuration. The tenant gets 422 `provider_not_allowed` before it could learn that a key is missing (`provider_not_configured`).
- Keys are `SecretStr` and must be printable ASCII without whitespace. A trailing newline from a secret file or a smart quote from a copy and paste stops startup, and the error names the field only.
- Base URLs must be absolute https URLs of printable ASCII, with no spaces, credentials, query or fragment, and a valid port. The value is parsed with both `urlsplit` and `httpx.URL`, and the two hosts must agree (a punycode host is compared in its ASCII form), so a URL that httpx would refuse fails at startup. Plain http is accepted only for `localhost`, `127.0.0.1` and `::1`, and never in production. Errors name the setting, never the value.
- The httpx client follows no redirects, so a 3xx is a `ProviderError`. It ignores proxies and other settings from the environment (`trust_env=False`) and verifies TLS certificates.
- Timeouts: 5 s to connect, and a total deadline of `timeout_s` (1 to 300 s) around the whole call with `asyncio.timeout`, so a server that trickles its body cannot hold the call past it. A client keeps at most 50 connections, 10 of them alive when idle.
- Body cap: a response may not exceed 4 MiB, checked on `Content-Length` and again while the body streams. Requests ask for `Accept-Encoding: identity`. A compressed success body is refused before it is read, and a compressed error status is mapped from its status alone, so a gzip bomb cannot expand in memory.
- Responses are validated: token counts are strict integers from 0 to 100000000 (`"7"` is refused), `model` is 1 to 128 printable characters and `finish_reason` at most 64. Any violation becomes `ProviderError`.
- Keys are never logged. Errors carry fixed messages and are raised `from None`, so neither the key, the URL nor the raw body reaches a message or a displayed exception chain. A provider error code is kept only when it is 1 to 64 lowercase letters or underscores. The httpx and httpcore loggers stay at WARNING, since they write full URLs. Prompts and response text are left out of reprs.
- Malformed input never escapes as a raw exception: an overflowing `Retry-After` date, a deeply nested JSON error body and a call on a closed client all become typed errors, and a prompt that cannot encode as UTF-8 gets refused before any provider runs.

### Abuse protection
- Rate limiting uses a sliding window in Redis, applied by one atomic Lua script. The two analytics rows are different: they count requests in flight instead of requests per window. 429 responses carry `Retry-After`. The buckets:

| Bucket | Limit | When Redis is down |
| - | - | - |
| Pre-auth, per IP (every `/api/v1` route except `healthz` and `readyz`) | 1200/min | open |
| Register, per IP | 10/hour | closed (503) |
| Login, per IP / per (email, IP) / per email | 30/min / 10 per 15 min / 50 per 15 min | closed (503) |
| Refresh, per IP | 120/min | closed (503) |
| Change password, per user | 5 per 15 min | closed (503) |
| Invitation creation, per tenant | 100/hour | closed (503) |
| Invitation accept, per user | 10 per 15 min | closed (503) |
| Per principal: user / API key | 600/min / 1200/min | open |
| Analytics in flight, per tenant | 4 at a time (429 `analytics_busy`) | open |
| Analytics in flight, per API process | 8 at a time (429 `analytics_busy`) | applies (kept in process memory) |

- Size limits: 1 MiB per body, 500 items per ingestion batch, a JSON depth limit, and a 256 KiB field cap applied after redaction. An execution holds at most 10000 spans (`too_large`), a tenant at most 1000 agents (`agent_limit`) and 10000 workflow versions (`workflow_limit`), a workflow definition at most 65536 bytes, and `GET /executions/{id}/events` returns at most 20 spans per page, while `/trace` returns the tree without payloads or attributes.
- Execution writes wait at most 5 s for a lock, then answer 503 with `Retry-After: 1`, so a writer queued behind a busy execution does not hold a connection until the 10 s `statement_timeout`.
- Text fields (names, emails, redaction keys, agent models, the audit log `action` filter) reject C0 and C1 control characters, line and paragraph separators and bidi overrides. An agent description follows the same rule but allows newlines and tabs.
- Shared resources are protected by `statement_timeout`, the analytics limits below, and runtime quotas (concurrent runs, tokens per day, cost per day; see [Workflow runs](#workflow-runs)).
- Analytics: every request runs in one transaction with `statement_timeout` lowered to 3 s, and a statement cancelled by it answers 503 `analytics_timeout` with `Retry-After: 5`. A tenant has at most 4 analytics requests in flight, counted in Redis by one Lua script, and a process at most 8, so tenants together cannot take all 15 pooled connections of a process. Both answer 429 `analytics_busy` with `Retry-After: 1`. When Redis is down, the tenant count fails open with a warning in the logs, and the process cap still holds. Windows are capped at 366 days on execution-level routes and 90 days on span-level routes, may not start before 2000-01-01, and are checked before a slot is taken. Timeseries refuses more than 2000 buckets.
- Celery messages carry only IDs, and the reaper tasks carry no arguments at all, while payloads stay redacted and encrypted in Postgres. The result backend is disabled (`result_backend=None`, `task_ignore_result=True`), the worker accepts JSON only, so a pickle message is rejected, and task arguments and results are hidden from logs (see [Logging and audit](#logging-and-audit)).
- The frontend relies on React escaping, never uses `dangerouslySetInnerHTML` for trace content, sets a strict CSP, and renders JSON payloads as text.

### Logging and audit
- Logs are structlog JSON. All stdlib loggers (uvicorn, celery, httpx, sqlalchemy) are routed through structlog's `ProcessorFormatter`, with the processor order `… → redaction → JSONRenderer`. A middleware log without query values replaces Uvicorn's access log. SQLAlchemy engines use `hide_parameters=True`. The `Authorization` header, cookies and request bodies are never logged.
- Celery keeps out of logging: `worker_hijack_root_logger` is off, and a receiver on `signals.setup_logging` calls `configure_worker_logging`, so worker and beat records go through the same processors as the API. That function also puts the `hide_task_data` filter on the root handler, in the worker only, which then rewrites `celery` records. On the task lines (received, succeeded, failed) it replaces `args`, `kwargs` and `return_value` with `[hidden]`. On the rejected message lines it keeps the exception of an unknown or invalid task and hides every other argument, body and headers included. A decode error and an unknown format keep no argument at all, because a decode error's repr carries the raw body; the traceback still gives the exception class and message. It drops the `TaskPool: Apply` debug line of `celery.concurrency.base`, which prints the whole message. The reapers log tenant ids, counts and error class names only, and the runner logs execution ids and error class names only.
- Audit events: register, login success and failure, refresh reuse detected, logout and logout-all, password change, tenant switch, invitation create, accept and revoke, member and role changes, ownership transfer, API key create and revoke, agent changes, workflow creation, tenant settings changes (retention, redaction, providers, quotas), execution and tenant deletion, retention runs, demo seeding. At runtime the audit table is insert-only.
- The tenancy actions are `member.role_changed`, `member.removed`, `tenant.ownership_transferred`, `tenant.settings_updated` (with the new values, written only when a value changes), `tenant.deleted`, `invitation.created`, `invitation.accepted` and `invitation.revoked`. Admins read their tenant's rows through `GET /audit-logs`, and RLS hides every other tenant's rows.
- The agent actions are `agent.created`, `agent.updated` (the names of the changed fields only, never the config content), `agent.activated` and `agent.deactivated`. SDK auto-registration also writes `agent.created`, with the calling API key or user as actor and `source: sdk` in the details.
- Creating a workflow version writes `workflow.created`, with the agent id and the name in the details, never the definition.
- Deleting an execution writes `execution.deleted`, with the `trace_id` in the details.
- `auth.tenant.switched` does not record the previous tenant id, because the target tenant's admins can read the row through `/audit-logs`.
- A failed login is written as `auth.login.failed` with a NULL tenant and a reason: `unknown_email`, `wrong_password`, `inactive`, `not_a_member`, `no_active_tenant` or `stale_password`. The email is never stored. When the email exists, the target is the user id.

### Infrastructure and supply chain
- Containers run as non-root with `no-new-privileges`, all capabilities dropped, and a read-only root filesystem where practical.
- Base images are pinned by digest. Python dependencies are hash-locked with `uv.lock`, and npm uses a lockfile.
- CI runs `pip-audit`, `npm audit`, Bandit and Semgrep, and Dependabot is configured.
- Secrets come only from the environment or Docker secrets. `.env.example` holds placeholders, and `.env` is git-ignored. In production mode the app refuses to start when a secret is a default, too short or missing.
- GitHub Actions use least-privilege `permissions:` and pinned action SHAs, and never print secrets.
- The broker URL `AGENTOPS_CELERY_BROKER_URL` is a secret setting. Only `redis://` and `rediss://` are accepted, a refused value is never echoed in the error, and the worker banner masks the password. The worker and beat refuse to start without it, and the API needs it only for `POST /workflows/{id}/runs`, which answers 503 `runtime_unavailable` without it.
- Beat writes its schedule file `celerybeat-schedule` in its working directory unless `-s` names another path. With a read-only root filesystem it needs `-s` with a writable path, and the repository ignores `celerybeat-schedule*` so the file is never committed.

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
5. External LLM integrations (Phase 3), reviewed in three parts as the steps that call providers landed, and passed with step 5b: see [reviews/phase-3-security-review.md](reviews/phase-3-security-review.md)
6. Production deployment (Phase 7), including an OWASP ZAP baseline scan against the running stack

Phase 4 (SDK) adds no numbered gate, but it gets the same review, step by step, in [reviews/phase-4-security-review.md](reviews/phase-4-security-review.md). Steps 1 (SDK core), 2 (transport) and 3 (integration against the real backend) pass, so the Phase 4 review is closed.

A critical finding blocks the phase.

## Known limitations and residual risks

- Redaction is heuristic. A secret in an unrecognised format inside free text can still be stored (encrypted). Users should not send secrets to their agents.
- The master key lives in the process environment, so a compromised API or worker host can decrypt data. KMS integration is future work.
- Members with the `viewer` role see decrypted payloads, because there are no field-level permissions yet.
- When Redis is unavailable, rate limiting fails closed on the auth buckets (503 `rate_limiter_unavailable`) and open on the pre-auth and per-principal buckets, to avoid dropping telemetry. The per tenant analytics limit fails open too, and the per process cap of 8 then bounds the load.
- SDK-side redaction runs in the customer's process, and the server cannot enforce it. It vendors the default rules only: no email or phone detection and no tenant keys, so a tenant's own denylist applies on the server alone.
- The SDK does not redact a secret inside `agent_name`. The server refuses such an execution item, and then every later item of that trace as `unknown_execution`, so the trace is lost.
- Plain objects with no dict form go through `repr`, so key redaction never sees their fields. Only the detectors run on the repr text.
- The SDK's card detector uses a greedy pattern instead of the server's possessive one, which needs Python 3.11. The parity test lists it as an intentional difference.
- The SDK sends batches in queue order from one thread, so a batch under retry holds back the ones behind it. With the defaults, one batch can hold the queue for several minutes during an outage, and new items are then dropped once the queue is full.
- The SDK reads proxy variables once, when the client is built, so later changes are ignored, and `NO_PROXY` follows urllib's matching rules instead of httpx's. `verify=False` turns TLS checking off and nothing warns about it.
- The SDK's total request deadline closes the socket from a timer thread. In a very narrow CPython race, the file descriptor number of the closed socket could be reused. Calling `shutdown()` on the socket would avoid it, but needs private httpcore access.
- A 200 or 422 reply with a `Content-Encoding` other than identity is never read, so its batch is dropped. Only a server that ignores `Accept-Encoding: identity` sends one.
- Past 10_000 open traces or 64 MiB of execution items, the SDK's oldest traces lose the repeated execution item and rely on it being stored already.
- An exception raised while the SDK adds an encoded item to a batch would lose that item without counting it in `dropped`. No current code path raises there.
- Registration reveals whether an email already has an account (409). Rate limits mitigate this; the fix (email verification) needs email infrastructure.
- Deleted data can persist in WAL and backups until they expire.
- The content being evaluated can influence model-based evaluation scores.
- Password hashing runs one Argon2 at a time per process by default (`configure_hashing_concurrency` is not wired to a setting yet), so one process serves about 20 logins per second before answering 503. This is tuned at deployment (Phase 7).
- Principal cache: the `stale` marker lasts 5 s, so a cache lookup that stays in flight longer than that can still write the old state back. Logout-all and password change mark only the cache keys that exist when they run, so a lookup in flight for a tenant with no key yet can cache the old `token_version` for up to 5 s, which stays within the few seconds the cache already allows.
- An unknown API key prefix is rejected slightly faster than a known prefix with a wrong secret. The prefix space is 36^8 and the secret is 256 bits, so this timing does not help guess a key.
- A correct login that overlaps a logout-all of the same user gets 401 and must be retried.
- An invitation accepted just before its inviter is removed keeps its role, because the accept committed first.
- Tenant deletion only marks the tenant and revokes its sessions. `tenant_data_keys` exists, but the purge job and crypto-shredding arrive with the worker.
- Redaction of traces is heuristic too. A secret in an unrecognised format inside a name, an error type, an object key or a metadata or attribute value is stored in plaintext and shown to every reader of the tenant.
- NUL is kept only inside encrypted payloads. `metadata` and `attributes` refuse it (422), because jsonb cannot store it.
- A deadlock reruns the whole transaction up to 3 attempts. A third deadlock in a row returns 500.
- Creating a new agent takes a per tenant lock held until commit, so batches that each register new agent names for one tenant run one after another. A burst of them can queue past 5 s and get 503. Registering agents in a short transaction of their own would avoid this; the lead has not decided yet.
- The GIN index on `executions.metadata` is never used under RLS (`jsonb_contains` is not `LEAKPROOF`), so the metadata filter checks every row the other conditions select, within the 10 s `statement_timeout`. Phase 2 accepts this until real volumes are measured.
- The settings require `AGENTOPS_MASTER_KEY` and `AGENTOPS_MASTER_KEY_ID`, but no deployed app sets them yet: the tests generate their own, and the dev `.env` holds only the database and Redis passwords.
- Computed costs are estimates from list prices: Anthropic prices as of 2026-11-03 and OpenAI prices as of 2026-12-08. Batch and prompt caching discounts are not applied. Long context rates are missing too, since the seed holds the base rate (Haiku 5.5 up to 100K prompt tokens, GPT-5.5 and GPT-5.4 under 272K), so long prompts are under-priced.
- A price change needs a new seed file and a new migration. Spans dated before a model's first `effective_from` are not priced, so backfilled history gets `unknown_model`, or `client_reported` when the client sent a cost.
- Provider base URLs and keys come from configuration, but the vocabulary of `allowed_providers` (`mock`, `openai`, `anthropic`) is still a code constant. A tenant therefore allows the OpenAI compatible provider as `openai` whatever its system name, and the server holds one OpenAI compatible endpoint at most.
- Whoever sets the configuration chooses where prompts go. The base URL checks stop malformed values and plain http outside local development, but there is no allowlist of provider hosts, since tenants cannot set them.
- An error handler that records frame locals or exception context (a Sentry style "include locals" option) could expose the request headers, provider key included. Nothing of the kind is configured.
- The provider layer is tested against httpx mock transports only, never against the real OpenAI or Anthropic endpoints. The connection limits and the 5 s connect timeout have no test.
- Agent config is checked by the same heuristic redaction engine, so a secret in an unknown format can still be stored in `config` and shown to every reader of the tenant. JSON inside a config string that repeats a key is always rejected, even when the repeat is harmless.
- CORS is not configured yet (frontend phase), and the CSRF defence of `/auth/refresh` relies on it.
- An analytics slot can leak when a worker crashes, when the release fails during a Redis outage, or when a request is cancelled a second time while its slot is being settled. A leaked slot stays taken while the tenant keeps getting requests through, and frees within 60 s once the tenant stops. A sorted set of request ids would remove this if it is ever seen.
- The analytics process cap of 8 is a constant chosen for SQLAlchemy's default pool (5 + 10). It is not read from the engine, so it must change with the pool size.
- `by_provider` on `/analytics/costs` has no cap, and its size grows with the number of free text providers that SDK users send.
- On rejected Celery message lines, the `exc_info` traceback is still logged. An unknown or invalid task line also keeps its exception argument, and whether those exceptions can carry message content has not been checked.
- `hide_task_data` matches Celery's format strings and logger names, so it is tied to the Celery 5 line (`celery[redis]>=5.7,<6`) and must be checked again on an upgrade.
- Workflow definitions are checked by the same heuristic redaction engine, so a secret in an unknown format can still be stored in plaintext in `workflows.definition`, shown to every reader of the tenant and sent to a provider when a run reaches the step.
- A URL inside a prompt or a tool arg is accepted. No v1 tool uses the network, so this matters only if a later tool does.
- The check at creation only proves that a referenced step comes earlier in the list. A branch can skip that step, and the run then fails with `invalid_reference` instead of at creation.
- Rolling back migration 0007 deletes every runtime execution and its spans, so run history is lost.
- Concurrent workflow creates are tested in one process, with two requests that meet at the lock. Several API processes are not tested.
- Each reaper batch handles at most 10000 executions per tenant per minute (20 rounds of 500), and leaves a row that stays locked for a later run. Real Linux fork workers and a real 60 s beat tick sending a message are not tested yet.
- No real Celery worker or broker ran in step 5b. The producer and the sends are tested with fakes and eager `apply()`, and the Celery `time_limit` backstop has never fired in a test.
- The daily quotas are checked before each llm call, not during it. Calls already in flight can pass a cap, by up to one call per running run.
- A run that crosses midnight counts in full on the day it ends, so its spend from before midnight counts on both days. The window errs on the safe side.
- 429 `quota_exceeded` carries no `Retry-After`, unlike the other 429 responses.
- A runtime execution that is open or ended today cannot be deleted, even by an owner, until it has ended and a new UTC day has begun. A runtime row in a terminal status with a null `ended_at` would always get 409; no code path is known to write one.
- A worker that dies during a run puts its message back in the queue (late acks), but the redelivery finds the row RUNNING and does nothing. The run waits for the runtime reaper, which fails it `deadline_s + 60` s after its start.
- When a tenant is deleted during a run, the run stops at its next status read and the row stays RUNNING, because both reapers skip deleted tenants. The tenant purge job will remove it.
- The runtime reaper writes no error message on the rows it fails, only `error_type`, since it holds no tenant cipher.
- The OpenAI compatible provider still sends `max_tokens`. A newer OpenAI model that expects `max_completion_tokens` and answers 400 fails the run with `invalid_request`.
- The quota index test checks the query plan on an empty table, not timings at volume.
