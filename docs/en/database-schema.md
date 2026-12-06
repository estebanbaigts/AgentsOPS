# Database schema

The database is PostgreSQL 16. The server generates every primary key as a time-ordered UUIDv7. Clients never choose a primary key; they supply `trace_id` / `span_id`, which are unique only within their tenant / execution. Timestamps are `timestamptz` in UTC. Columns ending in `_enc` hold envelope-encrypted blobs (see [security-model.md](security-model.md#encryption-at-rest)).

## Conventions

- Tenant-owned tables have `tenant_id uuid NOT NULL REFERENCES tenants ON DELETE CASCADE`, `UNIQUE (tenant_id, id)`, `ENABLE` and `FORCE ROW LEVEL SECURITY`, and explicit per-command policies that use the expression `NULLIF(current_setting('app.tenant_id', true), '')::uuid` (written `:tenant` below). When no tenant is set, the policies match zero rows and do not raise an error.
- References between tenant-owned rows use composite foreign keys `(tenant_id, x_id) → (tenant_id, id)`, so a row can never point at another tenant's row. Tables do not store arrays of IDs.
- Roles (details in [security-model.md](security-model.md#database-roles-and-row-level-security)):
  - `agentops_migrator`: owns all objects, `BYPASSRLS`, runs Alembic and operator CLI jobs. Never used by the API or worker at runtime.
  - `agentops_app`: runtime role for tenant data. Subject to RLS. No access to credential columns or to identity tables beyond what is listed.
  - `agentops_auth`: runtime role for pre-tenant lookups. It has `BYPASSRLS`, but its grants cover only identity tables (`users`, `memberships`, `invitations`, `refresh_tokens`, `api_keys`), `INSERT` on `audit_logs`, and on `tenants` `SELECT (id, name, slug, is_demo, retention_days, deleted_at)` and `INSERT (id, name, slug)`: registration creates the tenant before any tenant scope exists, and `/auth/me` lists membership names. No grant on any trace, evaluation or alert table, or on `tenant_data_keys`.
- `agentops_app` runs with `ALTER ROLE agentops_app SET statement_timeout = '10s'` and `idle_in_transaction_session_timeout = '30s'`.
- Money is stored as `numeric(14,6)` USD and durations as `integer` milliseconds.
- The server reads and writes these tables through SQLAlchemy Core tables with explicit column lists. Column grants such as `users.password_hash` and `api_keys.secret_hash` would make an ORM entity select fail, because it reads every column.

## Identity and tenancy

```
tenants                                          # RLS: SELECT/UPDATE USING (id = :tenant)
  id uuid PK
  name text NOT NULL
  slug text UNIQUE NOT NULL
  is_demo boolean NOT NULL DEFAULT false
  retention_days integer NOT NULL DEFAULT 30  CHECK (retention_days BETWEEN 1 AND 3650)
  redaction_config jsonb NOT NULL DEFAULT '{}'   # key-name allow/deny lists, email/phone toggles
  allowed_providers text[] NOT NULL DEFAULT '{mock}'
  quotas jsonb NOT NULL DEFAULT '{}'             # runtime concurrency, tokens/day, cost/day
  created_at timestamptz NOT NULL
  deleted_at timestamptz                         # set when deletion starts
  # agentops_app: SELECT, UPDATE (name, retention_days, redaction_config, allowed_providers, quotas, deleted_at)
  # agentops_auth: SELECT (id, name, slug, is_demo, retention_days, deleted_at), INSERT (id, name, slug)

tenant_data_keys                                 # tenant-owned, RLS
  tenant_id uuid, version integer, PK (tenant_id, version)
  wrapped_key bytea NOT NULL                     # AES-256-GCM, AAD = (tenant_id, version, master_key_id)
  master_key_id text NOT NULL
  created_at timestamptz NOT NULL, retired_at timestamptz
  # deleting all rows of a tenant = crypto-shredding of its live data

users                                            # global identity, no tenant_id
  id uuid PK
  email citext UNIQUE NOT NULL
  password_hash text NOT NULL                    # argon2id; readable by agentops_auth only
  display_name text
  is_active boolean NOT NULL DEFAULT true
  token_version integer NOT NULL DEFAULT 0       # bumped by logout-all / password change
  created_at, last_login_at timestamptz
  # agentops_app: column grant SELECT (id, email, display_name, is_active, created_at),
  # RLS policy: id = app.user_id OR EXISTS membership in :tenant
  # agentops_auth: SELECT, INSERT, UPDATE (password_hash, token_version, last_login_at, is_active)

memberships                                      # tenant-owned, RLS for app; auth role reads across tenants
  tenant_id uuid, user_id uuid FK users, PK (tenant_id, user_id)
  role text NOT NULL CHECK (role IN ('owner','admin','member','viewer'))
  created_at timestamptz
  # agentops_auth: SELECT, INSERT (at registration for the owner, otherwise only by accepting an invitation)
  # agentops_app: SELECT, UPDATE (role), DELETE (member endpoints)

invitations                                      # tenant-owned, forced RLS
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  email citext NOT NULL
  role text NOT NULL CHECK (role IN ('admin','member','viewer'))
  token_hash bytea UNIQUE NOT NULL               # SHA-256 of 256-bit token, shown once to the inviter
  invited_by uuid FK users ON DELETE SET NULL
  created_at, expires_at, accepted_at, revoked_at timestamptz
  accepted_by uuid FK users ON DELETE SET NULL
  UNIQUE (tenant_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL
  INDEX (tenant_id, created_at DESC, id DESC)
  # agentops_app: SELECT on every column except token_hash, INSERT, UPDATE (revoked_at)
  # agentops_auth: SELECT, UPDATE (accepted_at, accepted_by)

refresh_tokens                                   # forced RLS with no policy: only agentops_auth (BYPASSRLS) reads it
  id uuid PK
  user_id uuid FK users, tenant_id uuid FK tenants ON DELETE CASCADE
  family_id uuid NOT NULL
  token_hash bytea UNIQUE NOT NULL               # SHA-256 of 256-bit random token
  created_at, expires_at, rotated_at, revoked_at timestamptz
  replaced_by uuid NULL
  ip inet, user_agent text
  INDEX (user_id, tenant_id) WHERE revoked_at IS NULL

api_keys                                         # tenant-owned; lookup by prefix via agentops_auth
  id uuid PK, tenant_id uuid NOT NULL
  name text NOT NULL
  prefix char(8) UNIQUE NOT NULL                 # [a-z0-9]{8}; full key is aok_<prefix>_<secret>
  secret_hash bytea NOT NULL                     # HMAC-SHA256(pepper[pepper_version], prefix || ':' || secret)
  pepper_version smallint NOT NULL
  scopes text[] NOT NULL CHECK (scopes <@ ARRAY['ingest','read'])
  created_by uuid FK users
  created_at, expires_at, revoked_at timestamptz
  last_used_at timestamptz                       # updated at most once per minute
  creator_removed_at timestamptz                 # set when the creator is removed from the tenant
  # agentops_app: SELECT and UPDATE on creator_removed_at; GET /api-keys shows it
```

## Agents and executions

```
agents                                           # tenant-owned, forced RLS
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  name text NOT NULL, UNIQUE (tenant_id, name)   # CHECK 1 to 100 characters
  description text                               # CHECK at most 2000 characters
  source text NOT NULL CHECK (source IN ('ui','sdk'))   # 'sdk' = auto-registered on first execution
  provider text NULL                             # canonical gen_ai.system; NULL = not declared; CHECK 1 to 64 characters
  model text NULL                                # CHECK 1 to 128 characters
  status text NOT NULL CHECK (status IN ('active','inactive'))
  config jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(config) = 'object')   # non-secret; the API rejects URLs and secrets
  created_at, updated_at timestamptz
  INDEX (tenant_id, created_at DESC, id DESC)
  INDEX (tenant_id, name text_pattern_ops)       # name prefix filter (q)
  # the length CHECKs mirror the API limits
  # agentops_app: SELECT, INSERT, UPDATE (name, description, provider, model, status, config, updated_at); no DELETE
  # agentops_auth: no grant
  # statistics (count, success rate, last execution, cost) are computed from executions

workflows
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL
  version integer NOT NULL, UNIQUE (tenant_id, agent_id, name, version)
  definition jsonb NOT NULL                      # validated v1 schema; immutable
  created_by uuid, created_at timestamptz

executions
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  workflow_id uuid NULL, FK (tenant_id, workflow_id) → workflows
  trace_id char(32) NOT NULL, UNIQUE (tenant_id, trace_id)   # idempotency key for creation
  origin text NOT NULL CHECK (origin IN ('sdk','runtime','demo'))
  CHECK ((origin = 'runtime') = (workflow_id IS NOT NULL))
  name text                                      # optional label from the SDK
  status text NOT NULL CHECK (status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED'))
  input_enc bytea, output_enc bytea
  metadata jsonb NOT NULL DEFAULT '{}'           # redacted, queryable tags
  started_at, ended_at timestamptz
  last_event_at timestamptz                      # for the abandoned-execution reaper
  duration_ms integer
  input_tokens, output_tokens, total_tokens integer NOT NULL DEFAULT 0
  cost_usd numeric(14,6)                         # see "Cost semantics"
  cost_complete boolean NOT NULL DEFAULT true
  span_count integer NOT NULL DEFAULT 0
  error_type text, error_message_enc bytea
  created_at timestamptz NOT NULL

  INDEX (tenant_id, created_at DESC, id DESC)              # default list order, retention
  INDEX (tenant_id, agent_id, created_at DESC)
  INDEX (tenant_id, status, created_at DESC)
  INDEX (tenant_id, status, last_event_at) WHERE status IN ('PENDING','RUNNING')   # reapers
  INDEX USING gin (metadata jsonb_path_ops)                # metadata containment filter

spans
  id uuid PK, tenant_id uuid NOT NULL
  execution_id uuid NOT NULL, FK (tenant_id, execution_id) → executions ON DELETE CASCADE
  span_id char(16) NOT NULL, UNIQUE (tenant_id, execution_id, span_id)   # idempotent ingestion
  parent_span_id char(16)
  kind text NOT NULL CHECK (kind IN ('llm_call','tool_call','agent_decision','retry','error','custom'))
  name text NOT NULL
  status text NOT NULL CHECK (status IN ('ok','error','unset'))
  started_at timestamptz NOT NULL, ended_at timestamptz
  duration_ms integer
  attempt smallint NOT NULL DEFAULT 1
  input_enc bytea, output_enc bytea
  attributes jsonb NOT NULL DEFAULT '{}'         # redacted OTel-style attributes (+ agentops.redactions counts)
  provider text, model text                      # llm_call only
  input_tokens integer, output_tokens integer
  cost_usd numeric(14,6), price_id uuid FK model_prices
  cost_source text CHECK (cost_source IN ('computed','client_reported','unknown_model'))
  error_type text, error_message_enc bytea, stack_trace_enc bytea
  created_at timestamptz NOT NULL

  INDEX (tenant_id, execution_id, started_at)
  INDEX (tenant_id, kind, started_at DESC)
  INDEX (tenant_id, provider, model, started_at DESC) WHERE kind = 'llm_call'

model_prices                                     # global reference data; agentops_app: SELECT only
  id uuid PK
  provider text NOT NULL, model text NOT NULL    # model may be a prefix (longest match wins)
  input_usd_per_mtok numeric(12,6) NOT NULL
  output_usd_per_mtok numeric(12,6) NOT NULL
  effective_from date NOT NULL
  source_note text NOT NULL
  UNIQUE (provider, model, effective_from)
```

### Span merge rules

Spans are written with `INSERT ... ON CONFLICT (tenant_id, execution_id, span_id) DO UPDATE`, which merges columns as follows.

| Column group | Rule |
| - | - |
| `kind`, `name`, `parent_span_id`, `input_enc`, `attempt` | first non-null value wins (`COALESCE(spans.x, EXCLUDED.x)`) |
| `started_at` | `LEAST(spans.started_at, EXCLUDED.started_at)`; an end-only insert uses the end time and sets `attributes."agentops.start_missing" = true` |
| `ended_at`, `output_enc`, `status`, usage, cost, error fields | filled only from end / complete / point events, only if currently NULL / `unset` |
| `duration_ms` | recomputed from merged times |
| `attributes` | `spans.attributes || EXCLUDED.attributes` (existing keys win) |

Every ingested event must carry `kind` and `name`, so an end-only row is always valid.

### Cost semantics

Execution totals are recomputed from the execution's `llm_call` spans, in the same transaction as each span batch and each completion:

- `input_tokens`, `output_tokens` = `COALESCE(SUM(...), 0)`; `total_tokens` = their sum.
- `cost_usd` = `COALESCE(SUM(cost_usd), 0)` when every `llm_call` span has a known cost (or there are none); otherwise the sum of the known costs (NULL when none is known) with `cost_complete = false`.
- Usage on non-LLM spans is stored but never counted.

### Sorting and pagination

The default order is `(created_at DESC, id DESC)`. Sorting by `duration_ms` or `cost_usd` uses `NULLS LAST` with the cursor encoding a null flag, and requires a `from`/`to` window (max 90 days) so it stays bounded without extra indexes.

## Evaluations

```
evaluation_suites
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL
  criteria jsonb NOT NULL                        # [{key, evaluator, params, weight}]
  archived_at timestamptz                        # suites with runs are archived, not deleted
  created_by uuid, created_at, updated_at timestamptz

evaluation_runs
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  suite_id uuid NOT NULL, FK (tenant_id, suite_id) → evaluation_suites
  criteria_snapshot jsonb NOT NULL               # criteria as evaluated
  status text NOT NULL CHECK (status IN ('PENDING','RUNNING','COMPLETED','FAILED'))
  execution_filter jsonb NOT NULL
  summary jsonb                                  # {deterministic_mean, model_based_mean, pass_rate, n}
  started_at, finished_at, created_at timestamptz
  INDEX (tenant_id, suite_id, created_at DESC)

evaluation_results
  id uuid PK, tenant_id uuid NOT NULL
  run_id uuid NOT NULL, FK (tenant_id, run_id) → evaluation_runs ON DELETE CASCADE
  execution_id uuid NOT NULL, FK (tenant_id, execution_id) → executions ON DELETE CASCADE
  criterion_key text NOT NULL
  kind text NOT NULL CHECK (kind IN ('deterministic','model_based'))
  score numeric(5,4) CHECK (score BETWEEN 0 AND 1)
  passed boolean
  details jsonb NOT NULL DEFAULT '{}'            # explanation; judge provider/model/prompt version if model_based
  UNIQUE (tenant_id, run_id, execution_id, criterion_key)
  INDEX (tenant_id, execution_id)
```

## Alerts

```
alert_rules
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  name text NOT NULL
  metric text NOT NULL CHECK (metric IN ('failure_rate','avg_latency_ms','p95_latency_ms','cost_usd','consecutive_failures'))
  comparator text NOT NULL CHECK (comparator IN ('gt','gte'))
  threshold numeric NOT NULL
  window_minutes integer NOT NULL CHECK (window_minutes BETWEEN 1 AND 10080)
  agent_id uuid NULL, FK (tenant_id, agent_id) → agents
  min_executions integer NOT NULL DEFAULT 5
  cooldown_minutes integer NOT NULL DEFAULT 15
  enabled boolean NOT NULL DEFAULT true
  state text NOT NULL DEFAULT 'ok' CHECK (state IN ('ok','triggered'))
  last_evaluated_at, last_transition_at timestamptz

alert_events
  id uuid PK, tenant_id uuid NOT NULL
  rule_id uuid NOT NULL, FK (tenant_id, rule_id) → alert_rules ON DELETE CASCADE
  transition text NOT NULL CHECK (transition IN ('triggered','resolved'))
  observed_value numeric NOT NULL, threshold numeric NOT NULL
  occurred_at timestamptz NOT NULL
  notification_status text NOT NULL CHECK (notification_status IN ('pending','sent','failed','skipped'))
  notification_error text                        # generic, never contains URLs or payloads
  read_at timestamptz                            # in-app unread badge
  INDEX (tenant_id, occurred_at DESC)
  INDEX (tenant_id, rule_id, occurred_at DESC)
```

Webhook channels (stretch) will add `notification_channels` and an `alert_rule_channels(tenant_id, rule_id, channel_id)` join table with composite FKs; `url_enc` encrypted, plaintext `url_host` only.

## Audit

```
audit_logs
  id uuid PK
  tenant_id uuid NULL                            # NULL for pre-tenant events (failed login, register)
  actor_user_id uuid NULL, actor_api_key_id uuid NULL
  action text NOT NULL                           # 'auth.login.succeeded', 'api_key.revoked', ...
  target_type text, target_id text
  ip inet, user_agent text
  details jsonb NOT NULL DEFAULT '{}'            # redacted
  created_at timestamptz NOT NULL
  INDEX (tenant_id, created_at DESC)
```

Grants and policies: `agentops_app` has `INSERT, SELECT` only, with `FOR SELECT USING (tenant_id = :tenant)` and `FOR INSERT WITH CHECK (tenant_id = :tenant)`. `agentops_auth` has `INSERT` only (it is `BYPASSRLS`, so it can write NULL-tenant rows; it has no `SELECT`). Reading NULL-tenant rows is an operator task through the migrator role. Nobody at runtime can `UPDATE` or `DELETE` audit rows; audit retention is an operator job.

## Retention and deletion

- Retention: a nightly Celery job lists tenants through the auth role, then, per tenant in its own scoped transactions, deletes in batches `executions` with `created_at < now() - retention_days` (cascading to spans and evaluation results) and old `alert_events`, and writes one audit entry per run.
- Single execution: an admin calls `DELETE /executions/{id}`, and the deletion is audited.
- Tenant: `DELETE /tenant` (owner, confirmed by slug) sets `deleted_at` and revokes every refresh token of the tenant, so every credential of the tenant gets 401 from then on. With the worker and `tenant_data_keys`, it will also delete all `tenant_data_keys` rows (crypto-shredding of live data, committed first), then a worker job will delete the tenant row; `ON DELETE CASCADE` removes all tenant-owned rows.
- Guarantees: deleted rows disappear from the application immediately, but their ciphertext can survive in dead tuples, WAL and backups until vacuum and backup expiry. For a deleted tenant, those copies are unreadable only once no backup still holds its wrapped keys, so the backup retention period bounds true erasure. Rotating the master key after a tenant deletion shortens that window.
