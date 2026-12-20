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
  quotas jsonb NOT NULL DEFAULT '{}'             # concurrence du moteur d'exécution, tokens/jour, coût/jour ; une clé absente prend sa valeur par défaut (5 lancements, 1000000 tokens, 10 USD)
  created_at timestamptz NOT NULL
  deleted_at timestamptz                         # renseigné au début de la suppression
  # agentops_app : SELECT, UPDATE (name, retention_days, redaction_config, allowed_providers, quotas, deleted_at)
  # agentops_auth : SELECT (id, name, slug, is_demo, retention_days, deleted_at), INSERT (id, name, slug)

tenant_data_keys                                 # appartient au tenant, RLS forcée (migration 0005)
  tenant_id uuid, version integer CHECK (version >= 1), PK (tenant_id, version)
  wrapped_key bytea NOT NULL                     # AES-256-GCM, AAD = (tenant_id, version, master_key_id)
  master_key_id text NOT NULL                    # ID de la clé maîtresse qui a enveloppé cette ligne
  created_at timestamptz NOT NULL DEFAULT now(), retired_at timestamptz
  # la première écriture du tenant par les routes des exécutions crée la version 1 ; la DEK courante est la plus haute version non retirée
  # supprimer toutes les lignes d'un tenant = crypto-effacement de ses données vivantes
  # agentops_app : SELECT, INSERT ; pas d'UPDATE ni de DELETE
  # agentops_auth : aucun droit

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
  # 1000 agents au plus par tenant : l'API prend un verrou consultatif par tenant, insère, puis compte
  # les statistiques (nombre, taux de succès, dernière exécution, durée médiane, coût) sont calculées à partir des exécutions à chaque lecture

workflows                                        # appartient au tenant, RLS forcée (migration 0007)
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  name text NOT NULL                             # CHECK de 1 à 100 caractères imprimables
  version integer NOT NULL CHECK (version >= 1), UNIQUE (tenant_id, agent_id, name, version)
  definition jsonb NOT NULL                      # schéma v1 validé, stocké sous forme normalisée ; immuable
    CHECK (jsonb_typeof(definition) = 'object')
    CHECK (octet_length(definition::text) <= 65536)
  created_by uuid NULL                           # FK → users ON DELETE SET NULL, comme api_keys.created_by
  created_at timestamptz NOT NULL DEFAULT now()
  INDEX (tenant_id, agent_id, created_at DESC, id DESC)   # liste des versions, la plus récente en premier
  # agentops_app : SELECT, INSERT ; ni UPDATE ni DELETE, donc un changement crée une nouvelle version
  # agentops_auth : aucun droit
  # 10000 versions au plus par tenant : l'API prend un verrou consultatif par tenant, compte, puis numérote la version

executions                                       # appartient au tenant, RLS forcée (migration 0005)
  id uuid PK, tenant_id uuid NOT NULL, UNIQUE (tenant_id, id)
  agent_id uuid NOT NULL, FK (tenant_id, agent_id) → agents
  workflow_id uuid NULL                          # FK (tenant_id, workflow_id) → workflows (executions_workflow_fkey, migration 0007)
  trace_id char(32) NOT NULL CHECK (trace_id ~ '^[0-9a-f]{32}$'), UNIQUE (tenant_id, trace_id)   # clé d'idempotence pour la création
  origin text NOT NULL CHECK (origin IN ('sdk','runtime','demo'))
  CHECK ((origin = 'runtime') = (workflow_id IS NOT NULL))
  name text                                      # libellé facultatif fourni par le SDK
  status text NOT NULL CHECK (status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED'))
  input_enc bytea, output_enc bytea
  metadata jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object')   # étiquettes masquées et interrogeables
  started_at, ended_at timestamptz
  last_event_at timestamptz                      # mis à jour à la création, par les lots de spans, à la complétion et au démarrage runtime (pas à l'annulation) ; sur une ligne runtime PENDING, heure de la dernière mise en file ; lu par les tâches de nettoyage (reapers)
  duration_ms integer
  input_tokens, output_tokens, total_tokens integer NOT NULL DEFAULT 0
  cost_usd numeric(14,6)                         # voir "Sémantique des coûts"
  cost_complete boolean NOT NULL DEFAULT true
  span_count integer NOT NULL DEFAULT 0
  error_type text, error_message_enc bytea
  created_at timestamptz NOT NULL DEFAULT now()

  INDEX (tenant_id, created_at DESC, id DESC)              # ordre par défaut des listes, rétention
  INDEX (tenant_id, agent_id, created_at DESC)
  INDEX (tenant_id, status, created_at DESC)
  INDEX (tenant_id, status, last_event_at) WHERE status IN ('PENDING','RUNNING')   # tâches de nettoyage, lancements ouverts dans la requête des quotas
  INDEX (tenant_id, ended_at) WHERE origin = 'runtime'    # consommation des quotas runtime (executions_runtime_ended, migration 0008)
  INDEX USING gin (metadata jsonb_path_ops)                # prévu pour le filtre sur metadata ; inutilisé sous RLS (voir plus bas)
  # agentops_app : SELECT, INSERT, DELETE, UPDATE (status, started_at, ended_at, last_event_at, duration_ms,
  #   output_enc, input_tokens, output_tokens, total_tokens, cost_usd, cost_complete, span_count,
  #   error_type, error_message_enc)
  # agentops_auth : aucun droit

spans                                            # appartient au tenant, RLS forcée (migration 0005)
  id uuid PK, tenant_id uuid NOT NULL
  execution_id uuid NOT NULL, FK (tenant_id, execution_id) → executions ON DELETE CASCADE
  span_id char(16) NOT NULL CHECK (span_id ~ '^[0-9a-f]{16}$'), UNIQUE (tenant_id, execution_id, span_id)   # ingestion idempotente
  parent_span_id char(16) CHECK (parent_span_id ~ '^[0-9a-f]{16}$')
  kind text NOT NULL CHECK (kind IN ('llm_call','tool_call','agent_decision','retry','error','custom'))
  name text NOT NULL
  status text NOT NULL CHECK (status IN ('ok','error','unset'))
  started_at timestamptz NOT NULL, ended_at timestamptz
  duration_ms integer
  attempt smallint NOT NULL DEFAULT 1
  input_enc bytea, output_enc bytea
  attributes jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(attributes) = 'object')   # attributs façon OTel, masqués, + marqueurs du serveur
  provider text, model text                      # llm_call uniquement
  input_tokens integer, output_tokens integer
  cost_usd numeric(14,6), price_id uuid          # price_id FK → model_prices ON DELETE RESTRICT (migration 0006)
  cost_source text CHECK (cost_source IN ('computed','client_reported','unknown_model'))
  error_type text, error_message_enc bytea, stack_trace_enc bytea
  created_at timestamptz NOT NULL DEFAULT now()

  INDEX (tenant_id, execution_id, started_at)
  INDEX (tenant_id, kind, started_at DESC)
  INDEX (tenant_id, provider, model, started_at DESC) WHERE kind = 'llm_call'
  # agentops_app : SELECT, INSERT, DELETE, UPDATE (toutes les colonnes sauf id, tenant_id, execution_id,
  #   span_id et created_at)
  # agentops_auth : aucun droit

model_prices                                     # données de référence globales, sans tenant_id ni RLS (migration 0006)
  id uuid PK
  provider text NOT NULL                         # CHECK provider ~ '^[a-z0-9][a-z0-9._-]{0,63}$'
  model text NOT NULL                            # CHECK 1 à 128 caractères
  input_usd_per_mtok numeric(12,6) NOT NULL      # USD par million de tokens
  output_usd_per_mtok numeric(12,6) NOT NULL     # CHECK les deux prix >= 0
  effective_from date NOT NULL
  source_note text NOT NULL                      # CHECK 1 à 500 caractères : où le prix a été lu, et quand
  UNIQUE (provider, model, effective_from)
  # spans.price_id → model_prices ON DELETE RESTRICT, donc un prix utilisé par un span ne peut pas être supprimé
  # agentops_app : SELECT uniquement
  # agentops_auth : aucun droit
```

### Workflows

La migration 0007 crée `workflows` et ajoute `executions_workflow_fkey` : une exécution runtime désigne donc toujours un workflow de son propre tenant. Le CHECK `executions_runtime_workflow` liait déjà `workflow_id` à `origin = 'runtime'`. L'API mesure la taille de la définition sous sa forme texte jsonb avant l'insertion, donc une définition que le CHECK refuserait reçoit un 422 au lieu d'un 500.

Le downgrade de 0007 supprime toutes les exécutions qui ont un `workflow_id` (leurs spans partent avec elles par cascade), puis supprime la clé étrangère et la table. Une exécution runtime ne peut pas exister sans son workflow, et une ligne orpheline ferait échouer la clé étrangère lors d'un upgrade suivant. Les exécutions runtime existent depuis l'étape 5b, donc un retour en arrière au delà de 0007 fait perdre cet historique de lancements.

### Index des quotas runtime

La migration 0008 ajoute l'index partiel `executions_runtime_ended` sur `executions (tenant_id, ended_at) WHERE origin = 'runtime'`. La requête des quotas runtime compte les exécutions runtime ouvertes ou terminées depuis 00:00 UTC, et cet index sert la branche des exécutions terminées : la requête ne parcourt jamais les exécutions sdk du tenant, qui forment l'essentiel du volume. La branche des exécutions ouvertes utilise `executions_open_last_event`. La RLS et les droits ne changent pas, et le downgrade supprime l'index. Un test capture la vraie requête, lance EXPLAIN dessus avec les parcours séquentiels désactivés et vérifie que l'index est utilisé.

`last_event_at` sert aussi au runtime : `POST /workflows/{id}/runs` le fixe à l'heure de création, et la tâche de nettoyage des lancements en attente le met à jour avant chaque renvoi, donc sur une ligne runtime PENDING il donne l'heure de la dernière mise en file. Aucune colonne n'a été ajoutée pour cela.

### Prix des modèles

La migration 0006 crée `model_prices` et y charge 29 lignes depuis le fichier de seed `agentops_server/db/seed/model_prices_2026_12.json`, livré dans le paquet du serveur et lu avec `importlib.resources` :

| Fournisseur | Lignes | `effective_from` | Source |
| - | - | - | - |
| `anthropic` | 15 | 2026-11-03 | la grille tarifaire d'Anthropic mise en cache le 2026-11-03 |
| `openai` | 12 | 2026-12-08 | la page de tarifs d'OpenAI, lue le 2026-12-08 |
| `mock` | 2 | 2026-12-08 | synthétique : `mock-small` à 0.50 / 1.50, `mock-large` à 3.00 / 15.00 USD par million de tokens |

Un fichier de seed livré ne change jamais. Un changement de prix arrive sous forme d'un nouveau fichier de seed daté et d'une nouvelle migration qui insère des lignes avec un `effective_from` plus récent : les spans déjà valorisés gardent leur `price_id` et leur coût. Aucun rôle d'exécution ne peut écrire dans la table, donc aucun appel d'API ne peut modifier un prix.

Le downgrade de 0006 remet tous les `spans.price_id` à NULL avant de supprimer la clé étrangère et la table. Un upgrade suivant recharge les lignes avec de nouveaux id, et les anciens liens feraient échouer la clé étrangère.

### Règles de fusion des spans

Les spans sont écrits avec `INSERT ... ON CONFLICT (tenant_id, execution_id, span_id) DO UPDATE`, qui fusionne les colonnes comme suit. `status`, `output_enc`, l'usage, le coût et les champs d'erreur ne viennent que des événements `end`, `point` et `complete` ; un événement `start` insère `status = unset` et les laisse à NULL.

| Groupe de colonnes | Règle |
| - | - |
| `kind`, `name` | fixés par le premier événement et jamais modifiés. Un événement qui fait passer le kind à `llm_call` ou l'en fait sortir est rejeté (`validation`), parce que `provider`, `model` et `cost_source` en dépendent. Un changement entre deux autres kinds garde le premier kind et fusionne le reste. |
| `parent_span_id`, `provider`, `model`, `input_tokens`, `output_tokens`, `error_type`, `ended_at` | la première valeur non nulle l'emporte (`COALESCE(spans.x, EXCLUDED.x)`) |
| `input_enc`, `output_enc`, `error_message_enc`, `stack_trace_enc` | la première valeur non nulle l'emporte. Ces colonnes sont chiffrées après l'upsert, parce que chaque blob est lié à l'id de sa ligne. |
| `started_at` | `LEAST(spans.started_at, EXCLUDED.started_at)`. Une insertion qui ne porte que la fin prend l'heure de fin et positionne `attributes."agentops.start_missing" = true`, et le premier événement suivant qui porte une heure de début retire ce marqueur. |
| `status` | la première valeur autre que `unset` l'emporte |
| `attempt` | la colonne vaut 1 par défaut, donc 1 représente une tentative encore inconnue : la première valeur autre que 1 l'emporte |
| `cost_usd`, `cost_source`, `price_id` | le premier coût non nul l'emporte. `cost_source` et `price_id` viennent de l'événement qui a apporté ce coût. Tant qu'aucun coût n'est arrivé, `cost_source` garde sa première valeur non nulle. |
| `duration_ms` | recalculé à partir des heures fusionnées, borné entre 0 et 2^31-1 |
| `attributes` | `EXCLUDED.attributes || spans.attributes`, donc les clés existantes l'emportent. Quand le texte fusionné dépasserait 256 KiB, les attributs stockés restent tels quels et reçoivent `"agentops.truncated": true`. |

Chaque événement ingéré doit porter `kind` et `name`, donc une ligne créée par un événement de fin seul reste toujours valide.

Avant l'upsert, le serveur retire les clés d'attributs du client qui commencent par `agentops.`, masque les attributs et les plafonne dans le texte que stocke jsonb (les flottants comptent tels que jsonb les écrit, en virgule fixe), en gardant de la place pour ses marqueurs. Il ajoute ensuite `agentops.redactions` (nombre par classe) et `agentops.start_missing`. Une valeur stockée tient donc toujours dans la limite, et un événement qui n'ajoute rien ne pose jamais le marqueur de troncature.

Pour les spans `llm_call` seulement, `provider` vient de `gen_ai.system` (nettoyé des espaces, mis en minuscules, gardé seulement s'il correspond à `^[a-z0-9][a-z0-9._-]{0,63}$`) et `model` vient de `gen_ai.response.model`, sinon de `gen_ai.request.model` (1 à 128 caractères imprimables). Les autres kinds les laissent tous deux à NULL.

### Sémantique des coûts

Les événements `end`, `point` et `complete` renseignent `cost_source` sur les spans `llm_call`. Les autres kinds stockent le coût déclaré sans `cost_source` et ne sont jamais valorisés.

Quand un span `llm_call` n'a pas encore de coût stocké, le serveur cherche un prix :

| Résultat | `cost_usd` | `cost_source` | `price_id` |
| - | - | - | - |
| Un prix s'applique | calculé à partir du prix ; un `usage.cost_usd` du client est ignoré | `computed` | la ligne de prix |
| Aucun prix ne s'applique, le client a envoyé `usage.cost_usd` | le coût du client | `client_reported` | NULL |
| Aucun prix ne s'applique, pas de coût client | NULL | `unknown_model` | NULL |

Une fois qu'un span a un coût, les événements suivants ne le modifient plus (voir les règles de fusion). La recherche valorise le span tel que l'upsert va le fusionner : les valeurs stockées de `provider`, `model`, `input_tokens` et `output_tokens` l'emportent sur celles de l'événement. Un événement `start` qui apporte les attributs, suivi d'un événement `end` qui n'apporte que l'usage, est donc valorisé, et le prix correspond toujours au modèle stocké.

Règles de recherche :

- La recherche demande un fournisseur, un modèle et au moins un nombre de tokens. Un nombre absent vaut 0.
- La date du prix est la date UTC du `ended_at` du span, sinon de son `started_at`, sinon de l'heure du serveur. Seules les lignes dont `effective_from` tombe ce jour-là ou avant s'appliquent, et la plus récente d'entre elles est retenue. Un span daté d'avant le premier `effective_from` d'un modèle n'est pas valorisé.
- Une correspondance exacte sur `(provider, model)` l'emporte, même sur une ligne de préfixe plus récente. Sinon, une ligne dont le `model` est un préfixe du modèle du span ne s'applique que si le reste du nom correspond en entier à `[-@]([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}|latest)`. `gpt-4o-2024-08-06`, `gpt-4o-20240806` et `gpt-4o-latest` sont valorisés comme `gpt-4o`. `gpt-4o-mini` et `gpt-4o-2024-08-06-mini` ne le sont pas et n'ont aucun prix. Le motif utilise `[0-9]`, donc des chiffres Unicode ne passent jamais pour une date.
- Le coût vaut `(input_tokens * input_usd_per_mtok + output_tokens * output_usd_per_mtok) / 1000000`, arrondi au pair le plus proche à 6 décimales et plafonné à 99999999.999999, la limite de la colonne et des totaux.
- Chaque requête charge toute la table des prix en une seule requête SQL, au premier span à valoriser. Un lot de 500 spans fait au plus une requête de prix, plus une à chaque fois que la requête est rejouée après un deadlock.

Les totaux d'une exécution sont recalculés à partir de ses spans, dans la même transaction que chaque lot de spans et que chaque clôture, et ne sont jamais incrémentés :

- `input_tokens`, `output_tokens` = `COALESCE(SUM(...), 0)` sur les spans `llm_call` ; `total_tokens` = leur somme. Chacun est plafonné à 2^31-1.
- `cost_usd` = `COALESCE(SUM(cost_usd), 0)` quand tous les spans `llm_call` ont un coût connu (ou qu'il n'y en a aucun) ; sinon, c'est la somme des coûts connus (NULL si aucun n'est connu) avec `cost_complete = false`. Un span `llm_call` qui a seulement démarré n'a pas encore de coût, donc `cost_complete` reste à false jusqu'à ce qu'il se termine avec un coût. La somme est plafonnée à 99999999.999999.
- `span_count` compte tous les spans, et `last_event_at` prend l'heure de l'écriture.
- L'usage déclaré sur les spans non LLM est stocké mais jamais compté.

Une nouvelle exécution démarre avec `cost_usd = 0`.

### Filtre sur les métadonnées

`executions_metadata` (GIN, `jsonb_path_ops`) n'est jamais utilisé par le filtre sur les métadonnées de `GET /executions`. Sous RLS, Postgres applique la politique avant toute fonction qui n'est pas `LEAKPROOF`, et `jsonb_contains` ne l'est pas : le test d'inclusion s'exécute donc comme un filtre sur les lignes que les autres conditions sélectionnent. Le rendre utilisable demande un changement côté superutilisateur, une fenêtre de temps obligatoire ou un autre modèle de RLS, La phase 2 garde l'index et accepte ce parcours, parce qu'il ne lit que les lignes du tenant retenues par les autres filtres. Le choix se fera quand des volumes réels auront été mesurés.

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
- Exécution isolée : un admin appelle `DELETE /executions/{id}`, qui supprime ses spans par cascade et écrit une ligne d'audit `execution.deleted` avec le `trace_id`. Une exécution runtime ouverte ou terminée depuis 00:00 UTC compte dans les quotas du jour : elle reçoit donc un 409 `counted_in_quota` tant qu'elle n'est pas terminée et qu'un nouveau jour UTC n'a pas commencé.
- Tenant : `DELETE /tenant` (owner, confirmation par le slug) renseigne `deleted_at` et révoque tous les jetons de rafraîchissement du tenant, si bien que tous les identifiants du tenant reçoivent ensuite un 401. `tenant_data_keys` existe depuis la migration 0005, mais le rôle app ne peut pas y supprimer de ligne. Le worker supprimera toutes les lignes de `tenant_data_keys` (crypto-effacement des données vivantes, validé en premier), puis une tâche du worker supprimera la ligne du tenant ; `ON DELETE CASCADE` retirera toutes les lignes qui lui appartiennent.
- Garanties : les lignes supprimées disparaissent immédiatement de l'application, mais leur texte chiffré peut subsister dans les tuples morts, le WAL et les sauvegardes jusqu'au passage du vacuum et à l'expiration des sauvegardes. Pour un tenant supprimé, ces copies ne deviennent illisibles qu'une fois qu'aucune sauvegarde ne contient plus ses clés enveloppées : la durée de rétention des sauvegardes borne donc l'effacement réel. Faire tourner la clé maîtresse après la suppression d'un tenant raccourcit cette fenêtre.
