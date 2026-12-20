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
  quotas jsonb NOT NULL DEFAULT '{}'             # runtime concurrency, tokens/day, cost/day; a missing key takes its default (5 runs, 1000000 tokens, 10 USD)
  created_at timestamptz NOT NULL
  deleted_at timestamptz                         # set when deletion starts
  # agentops_app: SELECT, UPDATE (name, retention_days, redaction_config, allowed_providers, quotas, deleted_at)
  # agentops_auth: SELECT (id, name, slug, is_demo, retention_days, deleted_at), INSERT (id, name, slug)

tenant_data_keys                                 # tenant-owned, forced RLS (migration 0005)
  tenant_id uuid, version integer CHECK (version >= 1), PK (tenant_id, version)
  wrapped_key bytea NOT NULL                     # AES-256-GCM, AAD = (tenant_id, version, master_key_id)
  master_key_id text NOT NULL                    # ID of the master key that wrapped this row
  created_at timestamptz NOT NULL DEFAULT now(), retired_at timestamptz
  # the tenant's first write through the execution routes creates version 1; the current DEK is the highest version not retired
  # deleting all rows of a tenant = crypto-shredding of its live data
  # agentops_app: SELECT, INSERT; no UPDATE or DELETE
  # agentops_auth: no grant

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
  # at most 1000 agents per tenant: the API takes a per tenant advisory lock, inserts, then counts
  # statistics (count, success rate, last execution, median duration, cost) are computed from executions on each read

workflows                                        # tenant-owned, forced RLS (migration 0007)
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL                             # CHECK 1 to 100 characters, printable
  version integer NOT NULL CHECK (version >= 1), UNIQUE (tenant_id, agent_id, name, version)
  definition jsonb NOT NULL                      # validated v1 schema, stored normalised; immutable
    CHECK (jsonb_typeof(definition) = 'object')
    CHECK (octet_length(definition::text) <= 65536)
  created_by uuid NULL                           # FK → users ON DELETE SET NULL, like api_keys.created_by
  created_at timestamptz NOT NULL DEFAULT now()
  INDEX (tenant_id, agent_id, created_at DESC, id DESC)   # version list, newest first
  # agentops_app: SELECT, INSERT; no UPDATE or DELETE, so a change is a new version
  # agentops_auth: no grant
  # at most 10000 versions per tenant: the API takes a per tenant advisory lock, counts, then numbers the version

executions                                       # tenant-owned, forced RLS (migration 0005)
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  workflow_id uuid NULL                          # FK (tenant_id, workflow_id) → workflows (executions_workflow_fkey, migration 0007)
  trace_id char(32) NOT NULL CHECK (trace_id ~ '^[0-9a-f]{32}$'), UNIQUE (tenant_id, trace_id)   # idempotency key for creation
  origin text NOT NULL CHECK (origin IN ('sdk','runtime','demo'))
  CHECK ((origin = 'runtime') = (workflow_id IS NOT NULL))
  name text                                      # optional label from the SDK
  status text NOT NULL CHECK (status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED'))
  input_enc bytea, output_enc bytea
  metadata jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object')   # redacted, queryable tags
  started_at, ended_at timestamptz
  last_event_at timestamptz                      # set on creation, span batches, completion and a runtime start (not cancel); on a PENDING runtime row, the last enqueue time; read by the reapers
  duration_ms integer
  input_tokens, output_tokens, total_tokens integer NOT NULL DEFAULT 0
  cost_usd numeric(14,6)                         # see "Cost semantics"
  cost_complete boolean NOT NULL DEFAULT true
  span_count integer NOT NULL DEFAULT 0
  error_type text, error_message_enc bytea
  created_at timestamptz NOT NULL DEFAULT now()

  INDEX (tenant_id, created_at DESC, id DESC)              # default list order, retention
  INDEX (tenant_id, agent_id, created_at DESC)
  INDEX (tenant_id, status, created_at DESC)
  INDEX (tenant_id, status, last_event_at) WHERE status IN ('PENDING','RUNNING')   # reapers, open runs in the quota query
  INDEX (tenant_id, ended_at) WHERE origin = 'runtime'    # runtime quota usage (executions_runtime_ended, migration 0008)
  INDEX USING gin (metadata jsonb_path_ops)                # meant for the metadata filter; unused under RLS (see below)
  # agentops_app: SELECT, INSERT, DELETE, UPDATE (status, started_at, ended_at, last_event_at, duration_ms,
  #   output_enc, input_tokens, output_tokens, total_tokens, cost_usd, cost_complete, span_count,
  #   error_type, error_message_enc)
  # agentops_auth: no grant

spans                                            # tenant-owned, forced RLS (migration 0005)
  id uuid PK, tenant_id uuid NOT NULL
  execution_id uuid NOT NULL, FK (tenant_id, execution_id) → executions ON DELETE CASCADE
  span_id char(16) NOT NULL CHECK (span_id ~ '^[0-9a-f]{16}$'), UNIQUE (tenant_id, execution_id, span_id)   # idempotent ingestion
  parent_span_id char(16) CHECK (parent_span_id ~ '^[0-9a-f]{16}$')
  kind text NOT NULL CHECK (kind IN ('llm_call','tool_call','agent_decision','retry','error','custom'))
  name text NOT NULL
  status text NOT NULL CHECK (status IN ('ok','error','unset'))
  started_at timestamptz NOT NULL, ended_at timestamptz
  duration_ms integer
  attempt smallint NOT NULL DEFAULT 1
  input_enc bytea, output_enc bytea
  attributes jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(attributes) = 'object')   # redacted OTel-style attributes + server markers
  provider text, model text                      # llm_call only
  input_tokens integer, output_tokens integer
  cost_usd numeric(14,6), price_id uuid          # price_id FK → model_prices ON DELETE RESTRICT (migration 0006)
  cost_source text CHECK (cost_source IN ('computed','client_reported','unknown_model'))
  error_type text, error_message_enc bytea, stack_trace_enc bytea
  created_at timestamptz NOT NULL DEFAULT now()

  INDEX (tenant_id, execution_id, started_at)
  INDEX (tenant_id, kind, started_at DESC)
  INDEX (tenant_id, provider, model, started_at DESC) WHERE kind = 'llm_call'
  # agentops_app: SELECT, INSERT, DELETE, UPDATE (every column except id, tenant_id, execution_id,
  #   span_id and created_at)
  # agentops_auth: no grant

model_prices                                     # global reference data, no tenant_id and no RLS (migration 0006)
  id uuid PK
  provider text NOT NULL                         # CHECK provider ~ '^[a-z0-9][a-z0-9._-]{0,63}$'
  model text NOT NULL                            # CHECK 1 to 128 characters
  input_usd_per_mtok numeric(12,6) NOT NULL      # USD per million tokens
  output_usd_per_mtok numeric(12,6) NOT NULL     # CHECK both prices >= 0
  effective_from date NOT NULL
  source_note text NOT NULL                      # CHECK 1 to 500 characters: where the price was read, and when
  UNIQUE (provider, model, effective_from)
  # spans.price_id → model_prices ON DELETE RESTRICT, so a price that a span uses cannot be deleted
  # agentops_app: SELECT only
  # agentops_auth: no grant
```

### Workflows

Migration 0007 creates `workflows` and adds `executions_workflow_fkey`, so a runtime execution always points at a workflow of its own tenant. The `executions_runtime_workflow` CHECK already tied `workflow_id` to `origin = 'runtime'`. The API measures the definition size in the jsonb text form before the insert, so a definition that the CHECK would refuse gets 422 instead of a 500.

The downgrade of 0007 deletes every execution that has a `workflow_id` (their spans go with them by cascade), then drops the foreign key and the table. A runtime execution cannot exist without its workflow, and an orphan row would make a later upgrade fail on the foreign key. Runtime executions exist since step 5b, so a rollback through 0007 loses that run history.

### Runtime quota index

Migration 0008 adds the partial index `executions_runtime_ended` on `executions (tenant_id, ended_at) WHERE origin = 'runtime'`. The runtime quota query counts runtime executions that are open or ended since 00:00 UTC, and this index serves the ended branch, so the query never scans the tenant's sdk executions, which carry most of the volume. The open branch uses `executions_open_last_event`. RLS and grants are unchanged, and the downgrade drops the index. A test captures the real query, runs EXPLAIN on it with sequential scans disabled and checks that the index is used.

`last_event_at` also serves the runtime: `POST /workflows/{id}/runs` sets it to the creation time, and the pending reaper stamps it before each resend, so on a PENDING runtime row it is the last enqueue time. No column was added for it.

### Model prices

Migration 0006 creates `model_prices` and loads 29 rows from the seed file `agentops_server/db/seed/model_prices_2026_12.json`, which ships inside the server package and is read with `importlib.resources`:

| Provider | Rows | `effective_from` | Source |
| - | - | - | - |
| `anthropic` | 15 | 2026-11-03 | the Anthropic pricing table cached on 2026-11-03 |
| `openai` | 12 | 2026-12-08 | the OpenAI pricing page, read on 2026-12-08 |
| `mock` | 2 | 2026-12-08 | synthetic: `mock-small` at 0.50 / 1.50, `mock-large` at 3.00 / 15.00 USD per million tokens |

A shipped seed file never changes. A price change comes as a new dated seed file and a new migration that inserts rows with a later `effective_from`, so spans priced earlier keep their `price_id` and their cost. No runtime role can write the table, so no API call can change a price.

The downgrade of 0006 sets every `spans.price_id` to NULL before it drops the foreign key and the table. A later upgrade seeds the rows again with new ids, and old links would make the foreign key fail.

### Span merge rules

Spans are written with `INSERT ... ON CONFLICT (tenant_id, execution_id, span_id) DO UPDATE`, which merges columns as follows. `status`, `output_enc`, usage, cost and error fields come only from `end`, `point` and `complete` events; a `start` event inserts `status = unset` and leaves them NULL.

| Column group | Rule |
| - | - |
| `kind`, `name` | set by the first event and never updated. An event that switches the kind to or from `llm_call` is rejected (`validation`), because `provider`, `model` and `cost_source` depend on it. A switch between two other kinds keeps the first kind and merges the rest. |
| `parent_span_id`, `provider`, `model`, `input_tokens`, `output_tokens`, `error_type`, `ended_at` | first non-null value wins (`COALESCE(spans.x, EXCLUDED.x)`) |
| `input_enc`, `output_enc`, `error_message_enc`, `stack_trace_enc` | first non-null value wins. They are encrypted after the upsert, because each blob is bound to the id of its row. |
| `started_at` | `LEAST(spans.started_at, EXCLUDED.started_at)`. An end-only insert uses the end time and sets `attributes."agentops.start_missing" = true`, and the first later event that carries a start time removes the marker. |
| `status` | the first value other than `unset` wins |
| `attempt` | the column defaults to 1, so 1 stands for an attempt not yet known: the first value other than 1 wins |
| `cost_usd`, `cost_source`, `price_id` | the first non-null cost wins. `cost_source` and `price_id` come from the event that brought that cost. Before any cost arrives, `cost_source` keeps its first non-null value. |
| `duration_ms` | recomputed from the merged times, clamped between 0 and 2^31-1 |
| `attributes` | `EXCLUDED.attributes || spans.attributes`, so existing keys win. When the merged text would pass 256 KiB, the stored attributes stay as they are and get `"agentops.truncated": true`. |

Every ingested event must carry `kind` and `name`, so an end-only row is always valid.

Before the upsert, the server drops client attribute keys that start with `agentops.`, redacts the attributes, and caps them in the text jsonb stores (floats count as jsonb prints them, in fixed point), leaving room for its markers. It then adds `agentops.redactions` (counts per class) and `agentops.start_missing`. A stored value therefore always fits, and an event that adds nothing never sets the truncated marker.

For `llm_call` spans only, `provider` comes from `gen_ai.system` (stripped, lowercased, kept only when it matches `^[a-z0-9][a-z0-9._-]{0,63}$`) and `model` from `gen_ai.response.model`, else `gen_ai.request.model` (1 to 128 printable characters). Other kinds keep both NULL.

### Cost semantics

`cost_source` is set on `llm_call` spans by `end`, `point` and `complete` events. Other kinds store the reported cost with no `cost_source` and are never priced.

When an `llm_call` span has no cost stored yet, the server looks up a price:

| Result | `cost_usd` | `cost_source` | `price_id` |
| - | - | - | - |
| A price applies | computed from the price; a client `usage.cost_usd` is ignored | `computed` | the price row |
| No price applies, the client sent `usage.cost_usd` | the client cost | `client_reported` | NULL |
| No price applies, no client cost | NULL | `unknown_model` | NULL |

Once a span has a cost, later events never change it (see the merge rules). The lookup prices the span as the upsert will merge it: the stored `provider`, `model`, `input_tokens` and `output_tokens` win over the event's own values. A `start` event that brings the attributes followed by an `end` event that brings only usage is therefore priced, and the price always belongs to the stored model.

Lookup rules:

- The lookup needs a provider, a model and at least one token count. A missing count counts as 0.
- The price date is the UTC date of the span's `ended_at`, else of its `started_at`, else of the server time. Only rows with `effective_from` on or before that day apply, and the latest of them is used. A span dated before a model's first `effective_from` is not priced.
- An exact `(provider, model)` match wins, even over a newer prefix row. Otherwise a row whose `model` is a prefix of the span's model applies only when the rest of the name matches `[-@]([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}|latest)` in full. `gpt-4o-2024-08-06`, `gpt-4o-20240806` and `gpt-4o-latest` price as `gpt-4o`. `gpt-4o-mini` and `gpt-4o-2024-08-06-mini` do not, and get no price. The pattern uses `[0-9]`, so Unicode digits never count as a date.
- The cost is `(input_tokens * input_usd_per_mtok + output_tokens * output_usd_per_mtok) / 1000000`, rounded half to even to 6 decimals and capped at 99999999.999999, the cap of the column and of the totals.
- Each request loads the whole price table in one query, at its first span to price. A batch of 500 spans issues at most one price query, plus one each time the request reruns after a deadlock.

Execution totals are recomputed from the execution's spans, in the same transaction as each span batch and each completion, and never incremented:

- `input_tokens`, `output_tokens` = `COALESCE(SUM(...), 0)` over `llm_call` spans; `total_tokens` = their sum. Each is capped at 2^31-1.
- `cost_usd` = `COALESCE(SUM(cost_usd), 0)` when every `llm_call` span has a known cost (or there are none); otherwise the sum of the known costs (NULL when none is known) with `cost_complete = false`. An `llm_call` span that has only started has no cost yet, so `cost_complete` stays false until it ends with one. The sum is capped at 99999999.999999.
- `span_count` counts every span, and `last_event_at` takes the time of the write.
- Usage on non-LLM spans is stored but never counted.

A new execution starts with `cost_usd = 0`.

### Metadata filter

`executions_metadata` (GIN, `jsonb_path_ops`) is never used by the metadata filter of `GET /executions`. Under RLS, Postgres applies the policy before any function that is not `LEAKPROOF`, and `jsonb_contains` is not, so the containment check runs as a filter on the rows the other conditions select. Making it usable needs a superuser change, a required time window or a different RLS model, Phase 2 keeps the index and accepts that scan, because it only reads the tenant's own rows that the other filters select. The choice will be made once real volumes are measured.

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
- Single execution: an admin calls `DELETE /executions/{id}`, which deletes its spans by cascade and writes an `execution.deleted` audit row with the `trace_id`. A runtime execution that is open or ended since 00:00 UTC counts toward today's quotas, so it gets 409 `counted_in_quota` until it has ended and a new UTC day has begun.
- Tenant: `DELETE /tenant` (owner, confirmed by slug) sets `deleted_at` and revokes every refresh token of the tenant, so every credential of the tenant gets 401 from then on. `tenant_data_keys` exists since migration 0005, but the app role cannot delete from it. The worker will delete all `tenant_data_keys` rows (crypto-shredding of live data, committed first), then a worker job will delete the tenant row; `ON DELETE CASCADE` removes all tenant-owned rows.
- Guarantees: deleted rows disappear from the application immediately, but their ciphertext can survive in dead tuples, WAL and backups until vacuum and backup expiry. For a deleted tenant, those copies are unreadable only once no backup still holds its wrapped keys, so the backup retention period bounds true erasure. Rotating the master key after a tenant deletion shortens that window.
