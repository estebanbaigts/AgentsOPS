# Schéma de base de données

La base est en PostgreSQL 16. Le serveur génère toutes les clés primaires sous forme d'UUIDv7, ordonnés dans le temps. Un client ne choisit jamais de clé primaire : il fournit `trace_id` / `span_id`, qui ne sont uniques qu'à l'intérieur de son tenant / de son exécution. Les horodatages sont des `timestamptz` en UTC. Les colonnes qui se terminent par `_enc` contiennent des blobs chiffrés par enveloppe (voir [security-model.md](security-model.md#chiffrement-au-repos)).

## Conventions

- Les tables appartenant à un tenant ont `tenant_id uuid NOT NULL REFERENCES tenants ON DELETE CASCADE`, `UNIQUE (tenant_id, id)`, `ENABLE` et `FORCE ROW LEVEL SECURITY`, ainsi que des politiques explicites par commande fondées sur l'expression `NULLIF(current_setting('app.tenant_id', true), '')::uuid` (notée `:tenant` plus bas). Quand aucun tenant n'est défini, les politiques ne renvoient aucune ligne et ne lèvent pas d'erreur.
- Les références entre lignes d'un tenant passent par des clés étrangères composites `(tenant_id, x_id) → (tenant_id, id)`, si bien qu'une ligne ne peut jamais pointer vers la ligne d'un autre tenant. Aucune table ne stocke de tableau d'identifiants.
- Rôles (détails dans [security-model.md](security-model.md#rôles-de-base-de-données-et-sécurité-au-niveau-des-lignes)) :
  - `agentops_migrator` : propriétaire de tous les objets, `BYPASSRLS`, il exécute Alembic et les tâches CLI d'exploitation. L'API et le worker ne l'utilisent jamais à l'exécution.
  - `agentops_app` : rôle d'exécution pour les données des tenants. Il est soumis à la RLS. Il n'a accès ni aux colonnes d'identifiants secrets, ni aux tables d'identité au-delà de ce qui est listé.
  - `agentops_auth` : rôle d'exécution pour les recherches faites avant qu'un tenant soit connu. Il a `BYPASSRLS`, mais ses droits se limitent aux tables d'identité (`users`, `memberships`, `invitations`, `refresh_tokens`, `api_keys`), à `INSERT` sur `audit_logs`, et sur `tenants` à `SELECT (id, name, slug, is_demo, retention_days, deleted_at)` et `INSERT (id, name, slug)` : l'inscription crée le tenant avant qu'un tenant soit défini, et `/auth/me` liste le nom des memberships. Il n'a aucun droit sur les tables de traces, d'évaluations ou d'alertes, ni sur `tenant_data_keys`.
- `agentops_app` tourne avec `ALTER ROLE agentops_app SET statement_timeout = '10s'` et `idle_in_transaction_session_timeout = '30s'`.
- Les montants sont stockés en `numeric(14,6)` USD et les durées en `integer` millisecondes.
- Le serveur lit et écrit ces tables avec des tables SQLAlchemy Core et des listes de colonnes explicites. Les droits par colonne comme `users.password_hash` et `api_keys.secret_hash` feraient échouer un select d'entité ORM, qui lit toutes les colonnes.

## Identité et tenants

```
tenants                                          # RLS : SELECT/UPDATE USING (id = :tenant)
  id uuid PK
  name text NOT NULL
  slug text UNIQUE NOT NULL
  is_demo boolean NOT NULL DEFAULT false
  retention_days integer NOT NULL DEFAULT 30  CHECK (retention_days BETWEEN 1 AND 3650)
  redaction_config jsonb NOT NULL DEFAULT '{}'   # listes d'autorisation / de blocage par nom de clé, options e-mail/téléphone
  allowed_providers text[] NOT NULL DEFAULT '{mock}'
  quotas jsonb NOT NULL DEFAULT '{}'             # concurrence du moteur d'exécution, tokens/jour, coût/jour
  created_at timestamptz NOT NULL
  deleted_at timestamptz                         # renseigné au début de la suppression
  # agentops_app : SELECT, UPDATE (name, retention_days, redaction_config, allowed_providers, quotas, deleted_at)
  # agentops_auth : SELECT (id, name, slug, is_demo, retention_days, deleted_at), INSERT (id, name, slug)

tenant_data_keys                                 # appartient au tenant, RLS
  tenant_id uuid, version integer, PK (tenant_id, version)
  wrapped_key bytea NOT NULL                     # AES-256-GCM, AAD = (tenant_id, version, master_key_id)
  master_key_id text NOT NULL
  created_at timestamptz NOT NULL, retired_at timestamptz
  # supprimer toutes les lignes d'un tenant = crypto-effacement de ses données vivantes

users                                            # identité globale, sans tenant_id
  id uuid PK
  email citext UNIQUE NOT NULL
  password_hash text NOT NULL                    # argon2id ; lisible uniquement par agentops_auth
  display_name text
  is_active boolean NOT NULL DEFAULT true
  token_version integer NOT NULL DEFAULT 0       # incrémenté par la déconnexion globale / le changement de mot de passe
  created_at, last_login_at timestamptz
  # agentops_app : droit par colonne SELECT (id, email, display_name, is_active, created_at),
  # politique RLS : id = app.user_id OR EXISTS membership in :tenant
  # agentops_auth : SELECT, INSERT, UPDATE (password_hash, token_version, last_login_at, is_active)

memberships                                      # appartient au tenant, RLS pour app ; le rôle auth lit tous les tenants
  tenant_id uuid, user_id uuid FK users, PK (tenant_id, user_id)
  role text NOT NULL CHECK (role IN ('owner','admin','member','viewer'))
  created_at timestamptz
  # agentops_auth : SELECT, INSERT (à l'inscription pour l'owner, sinon seulement en acceptant une invitation)
  # agentops_app : SELECT, UPDATE (role), DELETE (endpoints des membres)

invitations                                      # appartient au tenant, RLS forcée
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  email citext NOT NULL
  role text NOT NULL CHECK (role IN ('admin','member','viewer'))
  token_hash bytea UNIQUE NOT NULL               # SHA-256 d'un jeton de 256 bits, affiché une seule fois à l'invitant
  invited_by uuid FK users ON DELETE SET NULL
  created_at, expires_at, accepted_at, revoked_at timestamptz
  accepted_by uuid FK users ON DELETE SET NULL
  UNIQUE (tenant_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL
  INDEX (tenant_id, created_at DESC, id DESC)
  # agentops_app : SELECT sur toutes les colonnes sauf token_hash, INSERT, UPDATE (revoked_at)
  # agentops_auth : SELECT, UPDATE (accepted_at, accepted_by)

refresh_tokens                                   # RLS forcée sans aucune politique : seul agentops_auth (BYPASSRLS) la lit
  id uuid PK
  user_id uuid FK users, tenant_id uuid FK tenants ON DELETE CASCADE
  family_id uuid NOT NULL
  token_hash bytea UNIQUE NOT NULL               # SHA-256 d'un jeton aléatoire de 256 bits
  created_at, expires_at, rotated_at, revoked_at timestamptz
  replaced_by uuid NULL
  ip inet, user_agent text
  INDEX (user_id, tenant_id) WHERE revoked_at IS NULL

api_keys                                         # appartient au tenant ; recherche par préfixe via agentops_auth
  id uuid PK, tenant_id uuid NOT NULL
  name text NOT NULL
  prefix char(8) UNIQUE NOT NULL                 # [a-z0-9]{8} ; la clé complète est aok_<prefix>_<secret>
  secret_hash bytea NOT NULL                     # HMAC-SHA256(pepper[pepper_version], prefix || ':' || secret)
  pepper_version smallint NOT NULL
  scopes text[] NOT NULL CHECK (scopes <@ ARRAY['ingest','read'])
  created_by uuid FK users
  created_at, expires_at, revoked_at timestamptz
  last_used_at timestamptz                       # mis à jour au plus une fois par minute
  creator_removed_at timestamptz                 # renseigné quand le créateur est retiré du tenant
  # agentops_app : SELECT et UPDATE sur creator_removed_at ; GET /api-keys l'affiche
```

## Agents et exécutions

```
agents                                           # appartient au tenant, RLS forcée
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  name text NOT NULL, UNIQUE (tenant_id, name)   # CHECK de 1 à 100 caractères
  description text                               # CHECK de 2000 caractères au plus
  source text NOT NULL CHECK (source IN ('ui','sdk'))   # 'sdk' = enregistré automatiquement à la première exécution
  provider text NULL                             # gen_ai.system canonique ; NULL = non déclaré ; CHECK de 1 à 64 caractères
  model text NULL                                # CHECK de 1 à 128 caractères
  status text NOT NULL CHECK (status IN ('active','inactive'))
  config jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(config) = 'object')   # non secret ; l'API refuse les URL et les secrets
  created_at, updated_at timestamptz
  INDEX (tenant_id, created_at DESC, id DESC)
  INDEX (tenant_id, name text_pattern_ops)       # filtre par préfixe du nom (q)
  # les CHECK de longueur reprennent les limites de l'API
  # agentops_app : SELECT, INSERT, UPDATE (name, description, provider, model, status, config, updated_at) ; pas de DELETE
  # agentops_auth : aucun droit
  # les statistiques (nombre, taux de succès, dernière exécution, coût) sont calculées à partir des exécutions

workflows
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL
  version integer NOT NULL, UNIQUE (tenant_id, agent_id, name, version)
  definition jsonb NOT NULL                      # schéma v1 validé ; immuable
  created_by uuid, created_at timestamptz

executions
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  workflow_id uuid NULL, FK (tenant_id, workflow_id) → workflows
  trace_id char(32) NOT NULL, UNIQUE (tenant_id, trace_id)   # clé d'idempotence pour la création
  origin text NOT NULL CHECK (origin IN ('sdk','runtime','demo'))
  CHECK ((origin = 'runtime') = (workflow_id IS NOT NULL))
  name text                                      # libellé facultatif fourni par le SDK
  status text NOT NULL CHECK (status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED'))
  input_enc bytea, output_enc bytea
  metadata jsonb NOT NULL DEFAULT '{}'           # étiquettes masquées et interrogeables
  started_at, ended_at timestamptz
  last_event_at timestamptz                      # pour la tâche de nettoyage (reaper) des exécutions abandonnées
  duration_ms integer
  input_tokens, output_tokens, total_tokens integer NOT NULL DEFAULT 0
  cost_usd numeric(14,6)                         # voir "Sémantique des coûts"
  cost_complete boolean NOT NULL DEFAULT true
  span_count integer NOT NULL DEFAULT 0
  error_type text, error_message_enc bytea
  created_at timestamptz NOT NULL

  INDEX (tenant_id, created_at DESC, id DESC)              # ordre par défaut des listes, rétention
  INDEX (tenant_id, agent_id, created_at DESC)
  INDEX (tenant_id, status, created_at DESC)
  INDEX (tenant_id, status, last_event_at) WHERE status IN ('PENDING','RUNNING')   # tâches de nettoyage
  INDEX USING gin (metadata jsonb_path_ops)                # filtre d'inclusion sur metadata

spans
  id uuid PK, tenant_id uuid NOT NULL
  execution_id uuid NOT NULL, FK (tenant_id, execution_id) → executions ON DELETE CASCADE
  span_id char(16) NOT NULL, UNIQUE (tenant_id, execution_id, span_id)   # ingestion idempotente
  parent_span_id char(16)
  kind text NOT NULL CHECK (kind IN ('llm_call','tool_call','agent_decision','retry','error','custom'))
  name text NOT NULL
  status text NOT NULL CHECK (status IN ('ok','error','unset'))
  started_at timestamptz NOT NULL, ended_at timestamptz
  duration_ms integer
  attempt smallint NOT NULL DEFAULT 1
  input_enc bytea, output_enc bytea
  attributes jsonb NOT NULL DEFAULT '{}'         # attributs façon OTel, masqués (+ compteurs agentops.redactions)
  provider text, model text                      # llm_call uniquement
  input_tokens integer, output_tokens integer
  cost_usd numeric(14,6), price_id uuid FK model_prices
  cost_source text CHECK (cost_source IN ('computed','client_reported','unknown_model'))
  error_type text, error_message_enc bytea, stack_trace_enc bytea
  created_at timestamptz NOT NULL

  INDEX (tenant_id, execution_id, started_at)
  INDEX (tenant_id, kind, started_at DESC)
  INDEX (tenant_id, provider, model, started_at DESC) WHERE kind = 'llm_call'

model_prices                                     # données de référence globales ; agentops_app : SELECT uniquement
  id uuid PK
  provider text NOT NULL, model text NOT NULL    # model peut être un préfixe (la correspondance la plus longue l'emporte)
  input_usd_per_mtok numeric(12,6) NOT NULL
  output_usd_per_mtok numeric(12,6) NOT NULL
  effective_from date NOT NULL
  source_note text NOT NULL
  UNIQUE (provider, model, effective_from)
```

### Règles de fusion des spans

Les spans sont écrits avec `INSERT ... ON CONFLICT (tenant_id, execution_id, span_id) DO UPDATE`, qui fusionne les colonnes comme suit.

| Groupe de colonnes | Règle |
| - | - |
| `kind`, `name`, `parent_span_id`, `input_enc`, `attempt` | la première valeur non nulle l'emporte (`COALESCE(spans.x, EXCLUDED.x)`) |
| `started_at` | `LEAST(spans.started_at, EXCLUDED.started_at)` ; une insertion qui ne porte que la fin prend l'heure de fin et positionne `attributes."agentops.start_missing" = true` |
| `ended_at`, `output_enc`, `status`, usage, coût, champs d'erreur | renseignés uniquement par les événements de fin / complets / ponctuels, et seulement s'ils valent encore NULL / `unset` |
| `duration_ms` | recalculé à partir des horodatages fusionnés |
| `attributes` | `spans.attributes || EXCLUDED.attributes` (les clés existantes l'emportent) |

Chaque événement ingéré doit porter `kind` et `name`, donc une ligne créée par un événement de fin seul reste toujours valide.

### Sémantique des coûts

Les totaux d'une exécution sont recalculés à partir de ses spans `llm_call`, dans la même transaction que chaque lot de spans et que chaque clôture :

- `input_tokens`, `output_tokens` = `COALESCE(SUM(...), 0)` ; `total_tokens` = leur somme.
- `cost_usd` = `COALESCE(SUM(cost_usd), 0)` quand tous les spans `llm_call` ont un coût connu (ou qu'il n'y en a aucun) ; sinon, c'est la somme des coûts connus (NULL si aucun n'est connu) avec `cost_complete = false`.
- L'usage déclaré sur les spans non LLM est stocké mais jamais compté.

### Tri et pagination

L'ordre par défaut est `(created_at DESC, id DESC)`. Le tri par `duration_ms` ou `cost_usd` utilise `NULLS LAST`, avec un curseur qui encode un indicateur de nullité, et il exige une fenêtre `from`/`to` (90 jours au maximum) pour rester borné sans index supplémentaire.

## Évaluations

```
evaluation_suites
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL
  criteria jsonb NOT NULL                        # [{key, evaluator, params, weight}]
  archived_at timestamptz                        # une suite qui a des runs est archivée, pas supprimée
  created_by uuid, created_at, updated_at timestamptz

evaluation_runs
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  suite_id uuid NOT NULL, FK (tenant_id, suite_id) → evaluation_suites
  criteria_snapshot jsonb NOT NULL               # critères tels qu'ils ont été évalués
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
  details jsonb NOT NULL DEFAULT '{}'            # explication ; fournisseur/modèle/version de prompt du juge si model_based
  UNIQUE (tenant_id, run_id, execution_id, criterion_key)
  INDEX (tenant_id, execution_id)
```

## Alertes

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
  notification_error text                        # message générique, ne contient jamais d'URL ni de payload
  read_at timestamptz                            # badge « non lu » dans l'application
  INDEX (tenant_id, occurred_at DESC)
  INDEX (tenant_id, rule_id, occurred_at DESC)
```

Les canaux webhook (extension) ajouteront `notification_channels` et une table de jointure `alert_rule_channels(tenant_id, rule_id, channel_id)` avec des clés étrangères composites ; `url_enc` est chiffré, et seul `url_host` est stocké en clair.

## Audit

```
audit_logs
  id uuid PK
  tenant_id uuid NULL                            # NULL pour les événements antérieurs au tenant (échec de connexion, inscription)
  actor_user_id uuid NULL, actor_api_key_id uuid NULL
  action text NOT NULL                           # 'auth.login.succeeded', 'api_key.revoked', ...
  target_type text, target_id text
  ip inet, user_agent text
  details jsonb NOT NULL DEFAULT '{}'            # masqué
  created_at timestamptz NOT NULL
  INDEX (tenant_id, created_at DESC)
```

Droits et politiques : `agentops_app` n'a que `INSERT, SELECT`, avec `FOR SELECT USING (tenant_id = :tenant)` et `FOR INSERT WITH CHECK (tenant_id = :tenant)`. `agentops_auth` n'a que `INSERT` (il est `BYPASSRLS`, donc il peut écrire des lignes sans tenant ; il n'a pas `SELECT`). La lecture des lignes sans tenant est une tâche d'exploitation qui passe par le rôle de migration. À l'exécution, personne ne peut faire `UPDATE` ni `DELETE` sur les lignes d'audit ; la rétention de l'audit est une tâche d'exploitation.

## Rétention et suppression

- Rétention : une tâche Celery nocturne liste les tenants via le rôle auth puis, pour chaque tenant et dans ses propres transactions limitées à ce tenant, supprime par lots les `executions` dont `created_at < now() - retention_days` (avec cascade vers les spans et les résultats d'évaluation) ainsi que les anciens `alert_events`. Elle écrit une entrée d'audit par passage.
- Exécution isolée : un admin appelle `DELETE /executions/{id}`, et la suppression est auditée.
- Tenant : `DELETE /tenant` (owner, confirmation par le slug) renseigne `deleted_at` et révoque tous les jetons de rafraîchissement du tenant, si bien que tous les identifiants du tenant reçoivent ensuite un 401. Avec le worker et `tenant_data_keys`, la suppression effacera aussi toutes les lignes de `tenant_data_keys` (crypto-effacement des données vivantes, validé en premier), puis une tâche du worker supprimera la ligne du tenant ; `ON DELETE CASCADE` retirera toutes les lignes qui lui appartiennent.
- Garanties : les lignes supprimées disparaissent immédiatement de l'application, mais leur texte chiffré peut subsister dans les tuples morts, le WAL et les sauvegardes jusqu'au passage du vacuum et à l'expiration des sauvegardes. Pour un tenant supprimé, ces copies ne deviennent illisibles qu'une fois qu'aucune sauvegarde ne contient plus ses clés enveloppées : la durée de rétention des sauvegardes borne donc l'effacement réel. Faire tourner la clé maîtresse après la suppression d'un tenant raccourcit cette fenêtre.
