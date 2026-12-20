# Contrat d'API (v1)

Chemin de base : `/api/v1`. JSON uniquement. Une fois l'API implémentée, le document OpenAPI généré par FastAPI (`/api/v1/openapi.json`) fait foi. Ce fichier fixe les conventions et la liste des endpoints.

## Conventions

Deux types d'identifiants authentifient les requêtes :
- UI : `Authorization: Bearer <access JWT>` (15 min). `POST /auth/refresh` lit le cookie httpOnly `agentops_refresh` (`Secure`, `SameSite=Strict`, chemin `/api/v1/auth`) et exige l'en-tête `X-AgentOps-Client: web`. Cet en-tête force un preflight CORS, et CORS n'autorise que l'origine de l'UI.
- SDK et machines : `Authorization: Bearer aok_<prefix>_<secret>` (clé d'API). Les scopes sont `ingest` (écriture des exécutions, des spans et des complétions) et `read` (endpoints de lecture). Les clés d'API ne peuvent pas appeler les endpoints d'administration des membres, des invitations, des clés, des journaux d'audit et du tenant, sauf `GET /tenant` avec le scope `read`. Une requête vers une route `/auth` dont le bearer est une clé `aok_` reçoit un 403, routes publiques comprises.

Le tenant vient toujours de l'identifiant. Aucun endpoint n'accepte `tenant_id` dans un chemin, une query ou un body, à deux exceptions près : `POST /auth/login` (facultatif) et `POST /auth/switch-tenant` (obligatoire). Dans ces deux cas, `tenant_id` sert seulement à choisir un des memberships de l'appelant, et un tenant dont l'appelant n'est pas membre est refusé. Les deux émettent une nouvelle paire de jetons.

Le serveur vérifie l'autorisation sur chaque route. Il lit le rôle de l'appelant dans `memberships` à chaque requête (avec un cache de quelques secondes), et le JWT ne porte aucun rôle.

Une ressource unique est renvoyée sous la forme `{ "data": { ... } }`.

Une liste utilise une pagination par clé (keyset) avec l'ordre stable `(sort_key, id)` :
```json
{ "data": [ ... ], "meta": { "next_cursor": "opaque-or-null", "limit": 50 } }
```
`limit` vaut 50 par défaut, 200 au maximum. Le curseur est le base64 des valeurs de tri de la dernière ligne. Le serveur le valide en entrée, et la RLS le rend inutilisable hors de son tenant.

Les erreurs suivent la RFC 7807 `application/problem+json` :
```json
{ "type": "https://agentops.dev/errors/validation", "title": "Validation failed",
  "status": 422, "detail": "...", "instance": "/api/v1/agents", "request_id": "...",
  "errors": [ { "loc": ["body", "name"], "msg": "..." } ] }
```
- Les erreurs de validation ne renvoient jamais la valeur soumise (les champs pydantic `input`, `ctx` et `url` sont retirés). Pour un champ inconnu, l'emplacement s'arrête à l'objet parent, donc la clé choisie par le client n'est pas renvoyée non plus.
- Les champs texte (noms, emails, clés de masquage, filtre `action` des journaux d'audit) refusent avec un 422 les caractères de contrôle C0 et C1, les séparateurs de ligne et de paragraphe et les surcharges bidi.
- Une ressource d'un autre tenant et une ressource inexistante renvoient toutes deux 404, jamais 403, ce qui empêche de sonder les ID. Un 403 signifie que la ressource vous appartient, mais que votre rôle ou votre scope n'autorise pas l'action.
- Les réponses 429 incluent `Retry-After`, sauf le 429 `quota_exceeded` de `POST /workflows/{workflow_id}/runs`.
- Les routes d'écriture des exécutions (`POST /executions`, `POST /executions/{id}/events`, `POST /executions/{id}/complete` et `POST /ingest`) attendent un verrou 5 s au plus. Au delà, elles répondent 503 `service_unavailable` avec `Retry-After: 1`, et le SDK réessaie.

Les filtres temporels sont `from` et `to`, en ISO-8601 avec fuseau horaire. La plage maximale est de 366 jours pour les requêtes au niveau des exécutions, et de 90 jours pour les analytics au niveau des spans et pour le tri par durée ou par coût.

Limites : le body de la requête fait au plus 1 MiB (413 sinon), un lot d'ingestion contient au plus 500 éléments, et un champ de payload fait au plus 256 KiB. Les valeurs plus grandes passent d'abord par le masquage, puis sont tronquées avec un marqueur `"agentops.truncated": true`. `metadata` et `attributes` sont mesurés dans le texte que stocke jsonb, où un flottant comme `1e-300` occupe 302 caractères en virgule fixe.

## Endpoints

La colonne Accès donne le rôle minimal pour les jetons utilisateur (`viewer` < `member` < `admin` < `owner`) et, après une barre oblique, le scope de clé d'API requis. Une entrée sans scope signifie que les clés d'API sont refusées.

### Auth
| Méthode | Chemin | Accès | Notes |
| - | - | - | - |
| POST | /auth/register | public | Crée un utilisateur et un tenant, et l'appelant en devient owner. Renvoie 201 avec la réponse de jetons, plus `user_id` et `tenant_id`. 10 par heure et par IP. Un email déjà pris reçoit un 409 `email_taken` (l'énumération via register est une limite documentée, atténuée par la limitation de débit). Un mot de passe trop faible reçoit un 422 `weak_password`. |
| POST | /auth/login | public | Body : `email`, `password`, `tenant_id` facultatif. Sans `tenant_id`, le membership valide le plus ancien est utilisé. Compartiments : 30/min par IP, 10 par 15 min par couple (email, IP), 50 par 15 min par email toutes IP confondues, pas de verrouillage strict. Un email inconnu, un mauvais mot de passe, un utilisateur inactif et un `tenant_id` dont l'utilisateur n'est pas membre reçoivent tous le même 401 `invalid_credentials`, avec un temps de réponse similaire. Un utilisateur sans membership valide reçoit un 403 `no_active_tenant`. |
| POST | /auth/refresh | cookie | Exige `X-AgentOps-Client: web` (403 `csrf` sinon). 120/min par IP. Fait tourner le jeton. Exige un membership valide et un utilisateur actif. Réutiliser un jeton déjà remplacé révoque toute la famille, sauf s'il s'agit du jeton immédiatement précédent dans les 30 s : la réponse est alors un 409 `refresh_in_progress` et le client réessaie avec son cookie le plus récent. Un rafraîchissement qui échoue en 401 efface le cookie. |
| POST | /auth/logout | user | Révoque la famille de jetons de rafraîchissement courante. 204, efface le cookie. |
| POST | /auth/logout-all | user | Incrémente `token_version` et révoque toutes les familles. 204, efface le cookie. |
| POST | /auth/switch-tenant | user | Body : `tenant_id`. L'appelant doit être membre du tenant cible, sinon 404. Révoque la famille courante et renvoie une nouvelle paire de jetons. |
| POST | /auth/change-password | user | Body : `current_password`, `new_password`. 5 par 15 min par utilisateur. Incrémente `token_version`, révoque toutes les familles et renvoie une nouvelle paire de jetons, ce qui garde l'appelant connecté. Un mot de passe actuel erroné reçoit un 403 `invalid_password`. |
| GET | /auth/me | user | Utilisateur, tenant actif, rôle, memberships (avec le nom des tenants). |
| POST | /invitations/accept | user | Body : `token`. 10 par 15 min par utilisateur. Un jeton inconnu, révoqué, expiré ou déjà accepté, un email invité différent de celui de l'utilisateur (comparé sans tenir compte de la casse) et un tenant supprimé reçoivent tous le même 404 `invitation_invalid`. Un utilisateur déjà membre du tenant reçoit un 409 `already_member`. Renvoie 200 avec `{tenant_id, role}`, puis l'utilisateur appelle `/auth/switch-tenant` pour travailler dans ce tenant. |

Login, refresh, switch-tenant et change-password renvoient `{"data": {"access_token": "...", "token_type": "bearer", "expires_in": 900}}` et posent le cookie de rafraîchissement : `agentops_refresh`, `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/api/v1/auth`, `Max-Age` 14 jours. Quand le hachage des mots de passe est saturé, les routes login, register et change-password répondent 503 avec `Retry-After`. Quand Redis est indisponible, les compartiments d'auth répondent 503 `rate_limiter_unavailable`.

### Administration du tenant
| Méthode | Chemin | Accès |
| - | - | - |
| GET | /tenant | viewer / read. Renvoie `id`, `name`, `slug`, `is_demo`, `retention_days`, `redaction_config`, `allowed_providers`, `quotas` et `created_at`. |
| PATCH | /tenant | admin. Champs : `name`, `retention_days` (1 à 3650), `redaction_config` (`denied_keys` et `allowed_keys` : jusqu'à 100 noms de 1 à 64 caractères imprimables chacun ; `redact_emails` et `redact_phones` : booléens), `allowed_providers` (un sous-ensemble de `mock`, `openai` et `anthropic`, sans doublon), `quotas` (`max_concurrent_runs` de 1 à 1000, `max_tokens_per_day` de 1 à 10^12, `max_cost_usd_per_day` supérieur à 0 et au plus 1000000 avec 6 décimales au plus, renvoyé sous forme de chaîne). Modifier `allowed_providers` ou `quotas` exige owner : un admin reçoit un 403 et rien n'est appliqué. Les types sont stricts : `true` ou `"5"` pour un entier et `"yes"` pour un booléen reçoivent un 422, comme les champs inconnus et les valeurs null. `redaction_config` et `quotas` remplacent l'objet stocké en entier. Renvoie 200 avec le tenant. Seuls les champs dont la valeur change sont écrits et audités : un PATCH qui ne change rien n'écrit aucune ligne d'audit. |
| DELETE | /tenant | owner. Body : `slug`, qui doit être égal au slug du tenant (422 `slug_mismatch` sinon). Renseigne `deleted_at`, révoque tous les jetons de rafraîchissement du tenant et renvoie 202 sans body. Tous les identifiants du tenant reçoivent ensuite un 401. La tâche de purge et le crypto-effacement arrivent plus tard avec le worker. |
| GET | /tenant/members | admin. Pagination par clé. Chaque élément contient `user_id`, `email`, `display_name`, `role` et `created_at`. |
| PATCH | /tenant/members/{user_id} | admin. Body : `role`. Le rôle actuel de la cible et le nouveau rôle doivent tous deux être ≤ au rôle de l'appelant (403 sinon) : seuls les owners modifient ou retirent une ligne owner, ou donnent le rôle owner. Le dernier owner ne peut pas être rétrogradé (409 `last_owner`). Un utilisateur inconnu ou d'un autre tenant reçoit un 404. Rétrograder un membre révoque ses invitations en attente dont le rôle dépasse le nouveau rôle. Renvoie 200 avec l'élément du membre. |
| DELETE | /tenant/members/{user_id} | admin, mêmes règles. Le dernier owner ne peut pas être retiré (409 `last_owner`). Supprime le membership, renseigne `creator_removed_at` sur les clés d'API que le membre a créées dans ce tenant, révoque ses invitations en attente et ses jetons de rafraîchissement pour ce tenant. Renvoie 204. |
| POST | /tenant/transfer-ownership | owner. Body : `user_id`, qui doit désigner un autre membre du tenant (404 sinon, 422 pour l'appelant lui-même). Dans une seule transaction, la cible devient owner et l'appelant devient admin. Renvoie 204. |
| POST | /invitations | admin. Body : `email`, `role` (`admin`, `member` ou `viewer`, donc au plus le rôle d'un appelant admin ; `owner` reçoit un 422). Un email déjà membre de ce tenant reçoit un 409 `already_member`. Inviter de nouveau un email révoque son invitation en attente, et une invitation concurrente du même email reçoit un 409 `invitation_pending`. Renvoie 202 avec `{id, email, role, expires_at, token}`, avec la même forme que l'email ait un compte ou non. Le jeton n'est affiché qu'une fois et se transmet hors bande (pas d'envoi d'email en v1). 100 par heure par tenant. |
| GET | /invitations | admin. Pagination par clé, triée par `created_at` puis `id`, en ordre décroissant. Chaque élément contient `id`, `email`, `role`, `invited_by`, `created_at`, `expires_at` et `status` (`pending`, `accepted`, `revoked` ou `expired`), jamais le hash du jeton. |
| DELETE | /invitations/{id} | admin. Révoque l'invitation et renvoie 204. Idempotent. Une invitation acceptée reçoit un 409 `invitation_accepted`, et l'invitation d'un autre tenant reçoit un 404. |
| GET | /api-keys | admin. Pagination par clé, triée par `created_at` puis `id`, en ordre décroissant. Un curseur invalide reçoit un 422. Chaque clé affiche `creator_removed_at`, renseigné quand son créateur est retiré du tenant. |
| POST | /api-keys | admin. Body : `name` (1 à 100 caractères), `scopes` (un sous-ensemble non vide de `ingest` et `read`), `expires_at` facultatif et dans le futur. Renvoie 201 avec la clé complète, affichée une seule fois. |
| DELETE | /api-keys/{id} | admin. Révoque la clé et renvoie 204. Idempotent. La clé d'un autre tenant reçoit un 404. |
| GET | /audit-logs | admin. Seulement les lignes du tenant (RLS). Pagination par clé, triée par `created_at` puis `id`, en ordre décroissant. Filtre `action` facultatif (égalité exacte). Chaque élément contient `id`, `action`, `actor_user_id`, `actor_api_key_id`, `target_type`, `target_id`, `ip`, `user_agent`, `details` et `created_at`. |

Quand Redis est indisponible, les compartiments de création et d'acceptation d'invitation répondent 503 `rate_limiter_unavailable`.

### Agents
| Méthode | Chemin | Accès |
| - | - | - |
| POST | /agents | member. Body : `name` (1 à 100 caractères), `description` facultative (2000 caractères au plus, retours à la ligne et tabulations acceptés), `provider`, `model` (1 à 128 caractères imprimables) et `config` (un objet JSON, `{}` par défaut). Crée l'agent avec `source = ui` et `status = active` et renvoie 201 avec l'élément. Un nom déjà utilisé dans le tenant reçoit un 409 `agent_name_taken`. Un tenant compte au plus 1000 agents : au delà, un nouvel agent reçoit un 409 `agent_limit`. |
| GET | /agents | viewer / read. Pagination par clé, triée par `created_at` puis `id`, en ordre décroissant. Filtres : `status`, `provider`, `source`, `q` (un préfixe du nom pris littéralement et sensible à la casse : `%` et `_` ne correspondent qu'à eux-mêmes). Chaque élément contient `id`, `name`, `description`, `source`, `provider`, `model`, `status`, `config`, `created_at` et `updated_at`. |
| GET | /agents/{agent_id} | viewer / read. Renvoie l'élément avec un objet `stats`. Un agent inconnu ou d'un autre tenant reçoit un 404. |
| PATCH | /agents/{agent_id} | member. Champs : `name`, `description`, `provider`, `model`, `config`. Un `description`, `provider` ou `model` à null l'efface, alors que `name` et `config` ne peuvent pas être null. `status` et `source` ne se modifient pas par PATCH, et les champs inconnus reçoivent un 422. `config` remplace l'objet stocké en entier. Les valeurs sont comparées telles que jsonb les stocke : `true`, `1` et `1.0` comptent comme des changements, et un nombre que jsonb réécrit (`1e20`, `-0.0`) non. Seuls les champs dont la valeur change sont écrits et audités : un PATCH qui ne change rien n'écrit rien. Un nom déjà utilisé reçoit un 409 `agent_name_taken`. Renvoie 200 avec l'élément. |
| POST | /agents/{agent_id}/activate, /deactivate | member. Idempotent : un agent déjà dans ce statut est renvoyé tel quel, sans ligne d'audit. Renvoie 200 avec l'élément. |

Chaque mutation ci-dessus répond 403 à une clé d'API, quels que soient ses scopes. Une clé avec le scope `ingest` ne crée un agent que d'une seule façon : l'enregistrement automatique du SDK, quand `POST /executions` ou un élément d'exécution de `/ingest` donne un `agent_name` inconnu. L'agent reçoit alors `source = sdk`, compte dans le plafond de 1000 agents (`agent_limit`) et écrit une ligne d'audit `agent.created` avec la clé comme acteur. Une clé ne modifie jamais un agent existant.

`provider` est descriptif. Il est nettoyé des espaces, mis en minuscules et doit correspondre à `^[a-z0-9][a-z0-9._-]{0,63}$`. Il n'est pas vérifié par rapport aux `allowed_providers` du tenant, qui encadrent les appels LLM côté serveur de la Phase 3.

`config` est un objet JSON de 16 KiB au plus (JSON UTF-8 compact) avec une profondeur d'imbrication de 8 au plus. Les clés font de 1 à 64 caractères imprimables, les chaînes ne doivent pas contenir de NUL, et NaN et Infinity sont refusés (422). Une clé ou une chaîne qui contient `://` ou commence par `www.` reçoit un 422 `config_url`. Quand le moteur de masquage, lancé avec la `redaction_config` du tenant, trouve quoi que ce soit dans une clé ou une valeur, la requête reçoit un 422 `config_secret`. Les chaînes qui contiennent du JSON (un objet, un tableau ou une chaîne littérale) sont décodées et vérifiées de la même façon, ce qui attrape une URL ou un secret échappé. Le JSON contenu dans une chaîne ne doit pas répéter une clé (422), parce qu'une clé répétée cacherait une valeur précédente aux vérifications. Les erreurs ne renvoient jamais la valeur rejetée.

`stats` est calculé à chaque lecture à partir des exécutions de l'agent, et la liste ne l'inclut pas :
- `executions` : le nombre d'exécutions.
- `success_rate` : COMPLETED divisé par COMPLETED + FAILED, ou null quand aucune n'a réussi ni échoué. Une annulation vient d'un utilisateur, elle ne compte donc pas.
- `last_execution_at` : le `created_at` le plus récent, ou null.
- `p50_duration_ms` : la médiane de `duration_ms` sur les exécutions COMPLETED et FAILED, ou null s'il n'y en a aucune.
- `total_cost_usd` : la somme des `cost_usd` des exécutions, donc des coûts connus seulement (voir la [sémantique des coûts](database-schema.md#sémantique-des-coûts)), et 0 s'il n'y en a aucun.

### Exécutions et traces
| Méthode | Chemin | Accès | Notes |
| - | - | - | - |
| POST | /executions | member / ingest | Body : `trace_id?` (32 caractères hexadécimaux en minuscules ; le serveur en génère un s'il manque), exactement un de `agent_id` et `agent_name`, `name?` (1 à 100 caractères imprimables), `input?`, `metadata?` (un objet JSON), `started_at?` (heure du serveur par défaut). Crée l'exécution en RUNNING avec `origin = sdk` et renvoie 201 avec la synthèse. Rejouer un `trace_id` connu renvoie 200 avec la ligne existante et ne change rien. Un `agent_name` inconnu enregistre automatiquement un agent (`source = sdk`), et à 1000 agents un nouveau nom reçoit un 409 `agent_limit`. Un `agent_id` inconnu reçoit un 404. Un agent inactif reçoit un 409 `agent_inactive`, pour les nouvelles exécutions uniquement. Un secret dans `name`, `agent_name` ou une clé de `metadata` reçoit un 422. |
| GET | /executions | viewer / read | Pagination par clé, `limit` de 1 à 200 (50 par défaut). Filtres : `agent_id`, `status`, `origin`, `provider` et `model` (l'exécution a un span `llm_call` correspondant), `from` et `to` sur `created_at` (`to` après `from`, 366 jours d'écart au plus), `min_duration_ms`, `has_error` (`true` veut dire FAILED, `false` tout autre statut), `metadata` (un objet JSON de 2000 caractères au plus, comparé par inclusion jsonb ; NUL, NaN et les surrogates isolés reçoivent un 422), `q` (un préfixe du nom de 1 à 100 caractères imprimables, pris littéralement et sensible à la casse). Tri : `created_at` (par défaut), `duration_ms` ou `cost_usd`, toujours en ordre décroissant. Les deux derniers placent les null à la fin et exigent `from` et `to` à 90 jours d'écart au plus. Les paramètres inconnus et les curseurs invalides reçoivent un 422. Les éléments sont des synthèses sans payloads. |
| GET | /executions/{id} | viewer / read | La synthèse, plus `input`, `output` et `error_message` déchiffrés. |
| GET | /executions/{id}/events | viewer / read | Les spans triés par heure de début puis par `id`, avec leurs `attributes` et `input`, `output`, `error_message` et `stack_trace` déchiffrés. Pagination par clé avec `limit` de 1 à 20 (20 par défaut), pour qu'une page contienne une quantité bornée de payload. |
| GET | /executions/{id}/trace | viewer / read | L'arbre entier en une réponse, sans payloads ni attributs : `execution_id`, `trace_id`, `status`, `totals` par kind de span (`count`, `input_tokens`, `output_tokens`, `cost_usd`) et `spans`, chacun avec ses `children`. Un span dont le parent est inconnu se rattache à l'exécution, un cycle de parents est coupé à son span le plus ancien, et les spans au delà de 64 niveaux deviennent frères de leur parent. |
| POST | /executions/{id}/events | member / ingest | Body : `items`, 500 événements de span au plus, avec les résultats par élément de `/ingest`. `type` et `trace_id` sont facultatifs ici, et un `trace_id` différent de celui de l'exécution reçoit `validation`. Une exécution inconnue reçoit un 404 pour toute la requête. |
| POST | /executions/{id}/complete | member / ingest | Body : `status` (`COMPLETED` ou `FAILED`), `output?`, `error?` (`type` de 1 à 128 caractères imprimables, `message?`), `ended_at?` (heure du serveur par défaut). Renvoie 200 avec la synthèse. Le même statut terminal une deuxième fois est sans effet (200), et tout autre statut reçoit un 409 `already_terminal`. Une exécution dont l'origine n'est pas `sdk` reçoit un 422, tout comme un secret dans `error.type`. |
| POST | /executions/{id}/cancel | member | Utilisateurs uniquement. Une exécution PENDING ou RUNNING, quelle que soit son origine, passe en CANCELLED, avec `ended_at` à l'heure du serveur. Une exécution déjà CANCELLED est renvoyée telle quelle (200), et un autre statut terminal reçoit un 409 `already_terminal`. |
| DELETE | /executions/{id} | admin | Supprime l'exécution et ses spans, écrit une ligne d'audit `execution.deleted` avec le `trace_id`, et renvoie 204. Une exécution runtime en PENDING ou RUNNING, ou terminée depuis 00:00 UTC aujourd'hui, reçoit un 409 `counted_in_quota`, parce qu'elle compte dans les quotas runtime du jour. Une exécution inconnue reçoit un 404. |
| POST | /ingest | member / ingest | Endpoint de lot du SDK. Voir plus bas. |

La synthèse d'une exécution contient `id`, `agent_id`, `workflow_id`, `trace_id`, `origin`, `name`, `status`, `metadata`, `started_at`, `ended_at`, `last_event_at`, `duration_ms`, `input_tokens`, `output_tokens`, `total_tokens`, `cost_usd`, `cost_complete`, `span_count`, `error_type` et `created_at`.

Un `trace_id` n'est pas un secret, donc une écriture ne doit pas permettre à une clé de lire une exécution. Une clé d'API sans le scope `read` ne reçoit donc que `id`, `trace_id` et `status` quand `POST /executions` rejoue une trace connue (200) et depuis `/complete`. Le 201 d'une création renvoie la synthèse complète de ce que l'appelant vient d'envoyer.

Un deadlock entre deux écrivains relance toute la transaction, jusqu'à 3 tentatives.

### Moteur d'exécution (runtime)
| Méthode | Chemin | Accès |
| - | - | - |
| POST | /agents/{agent_id}/workflows | member. Body : `name` (1 à 100 caractères imprimables, nettoyé des espaces) et `definition` (le schéma v1, voir [architecture.md](architecture.md#moteur-dexécution-runtime-côté-serveur)). Les champs inconnus reçoivent un 422. Crée la version suivante de ce nom pour l'agent, en commençant à 1. Renvoie 201 avec `id`, `agent_id`, `name`, `version`, `definition` (la forme stockée, valeurs par défaut comprises), `created_by` et `created_at`. Un agent inconnu ou celui d'un autre tenant reçoit un 404. Un tenant détient au plus 10000 versions de workflows, donc une création au delà reçoit un 409 `workflow_limit`. |
| GET | /agents/{agent_id}/workflows | viewer / read. Pagination par clé triée par `created_at` puis `id`, en ordre décroissant, donc la version la plus récente vient en premier. Filtre `name` facultatif (correspondance exacte). Chaque élément a `id`, `agent_id`, `name`, `version`, `created_by` et `created_at`, sans la définition. Un agent inconnu ou celui d'un autre tenant reçoit un 404. |
| GET | /workflows/{workflow_id} | viewer / read. Renvoie l'élément avec sa `definition`. Un workflow inconnu ou celui d'un autre tenant reçoit un 404. |
| POST | /workflows/{workflow_id}/runs | member. Body : `input`, un objet JSON vérifié par rapport à l'`input_schema` du workflow (`{}` par défaut, et le body peut être omis). Les champs inconnus reçoivent un 422. Vérifie les quotas, crée une exécution runtime en PENDING, la committe, puis la met en file. Renvoie 202 avec la synthèse de l'exécution (`id`, `status` `PENDING`, `workflow_id`, `created_at` et les autres champs de la synthèse). Un workflow inconnu ou celui d'un autre tenant reçoit un 404. Les autres erreurs sont listées plus bas. |

Les routes de création et de lancement répondent 403 à une clé d'API, quels que soient ses scopes. Aucune route ne modifie ni ne supprime une version : un changement crée une nouvelle version. Une création écrit une ligne d'audit `workflow.created` avec l'id de l'agent et le nom dans les détails, jamais la définition.

Les versions d'un même nom sont numérotées sous un verrou par tenant, donc deux créations simultanées obtiennent 1 et 2 au lieu d'un 500. Dans la liste d'un agent, l'ordre du plus récent au plus ancien suit l'ordre des versions : le `created_at` d'une nouvelle version est au moins 1 µs après celui de la version la plus récente de l'agent, il peut donc porter des microsecondes (par exemple `...39.000001Z`).

Une définition rejetée reçoit l'une de ces erreurs, et aucune ne reprend la valeur soumise :
- `validation` (422) : les erreurs de schéma, une définition de plus de 65536 octets (mesurée sur le JSON brut puis de nouveau sur le texte jsonb stocké), et les erreurs de référence ou de branche, dont le message donne le chemin, par exemple `steps[1].then: must name a step after the branch`. Un `type` d'étape invalide reçoit le message fixe `type must be llm, tool or branch`. Une table `input_schema.properties` ou une table `args` d'outil invalide reçoit une seule erreur fixe qui ne nomme aucune clé, si bien que des milliers d'entrées invalides ne donnent toujours qu'une erreur.
- `provider_not_allowed` (422) : une étape `llm` désigne un fournisseur absent des `allowed_providers` du tenant. `detail` donne l'id de l'étape.
- `definition_secret` (422) : le moteur de masquage, lancé avec la `redaction_config` du tenant, a trouvé quelque chose dans une chaîne, dans une clé ou dans les clés du JSON contenu dans une chaîne. `detail` donne le chemin du champ, par exemple `steps[0].prompt_template contains a secret`, et une clé est signalée sous le chemin de son parent.

Une demande de lancement reçoit l'une de ces erreurs, et aucune ne reprend l'entrée :
- `validation` (422) : `input.<name>: required`, `input.<name>: must be ...` (par exemple `must be a string of at most 16384 characters` ou `must be an integer`), `input: unknown property`, qui ne cite pas le nom, et `input must be at most 262144 bytes as JSON` quand le masquage devrait tronquer l'entrée.
- `quota_exceeded` (429) : `detail` vaut `concurrent_runs`, `tokens_per_day` ou `cost_usd_per_day`, le premier quota épuisé (voir [architecture.md](architecture.md#quotas)). Ce 429 ne porte pas de `Retry-After`.
- `runtime_unavailable` (503) : le serveur n'a pas d'`AGENTOPS_CELERY_BROKER_URL`, donc il ne peut pas mettre de lancement en file.

Un 202 signifie que la ligne est committée. Si la mise en file elle-même échoue, la route répond quand même 202, et la tâche de nettoyage du runtime renvoie le lancement au bout de 5 minutes. Le lancement continue ensuite dans le worker : `GET /executions/{id}` donne son statut, sa sortie et son erreur, `/events` et `/trace` ses spans, et `POST /executions/{id}/cancel` l'arrête. Un lancement en échec a un `error_type` tiré de la liste de [architecture.md](architecture.md#types-derreur).

### Monitoring LLM et analytics
| Méthode | Chemin | Accès | Notes |
| - | - | - | - |
| GET | /analytics/overview | viewer / read | Niveau exécution, fenêtre de 366 jours au plus. Totaux, statuts, taux de succès, latence, tokens, coût, agents les plus actifs et erreurs par `error_type`. |
| GET | /analytics/timeseries | viewer / read | Niveau exécution, fenêtre de 366 jours au plus. Exécutions, échecs, coût et tokens par intervalle. Accepte aussi `bucket`. |
| GET | /analytics/costs | viewer / read | Niveau span, fenêtre de 90 jours au plus. Coût par agent, provider et modèle, et part des prix inconnus. |
| GET | /analytics/latency | viewer / read | Niveau span, fenêtre de 90 jours au plus. Histogramme et percentiles des exécutions, et percentiles par kind de span. |
| GET | /analytics/llm | viewer / read | Niveau span, fenêtre de 90 jours au plus. Par provider et modèle : appels, erreurs, tokens, latence et coût. |

Toutes les routes acceptent les filtres `from`, `to`, `agent_id`, `provider`, `model`, `status` et `origin`. Les paramètres inconnus et les valeurs invalides reçoivent un 422, et l'erreur ne reprend jamais la valeur.
- `from` et `to` portent sur le `created_at` de l'exécution, `from` inclus et `to` exclu. Sans `to`, la fenêtre se termine maintenant, et sans `from` elle commence 7 jours avant `to`, si bien qu'un `from` dans le futur sans `to` reçoit un 422. `to` doit être après `from`, aucun des deux ne peut précéder `2000-01-01T00:00:00Z`, et la fenêtre est plafonnée à 366 jours sur overview et timeseries, et à 90 jours sur costs, latency et llm. Ces vérifications passent avant la prise d'un slot de concurrence.
- `provider` suit la règle des agents (nettoyé des espaces, mis en minuscules, `^[a-z0-9][a-z0-9._-]{0,63}$`) et `model` fait de 1 à 128 caractères imprimables. `status` est l'un des cinq statuts d'exécution, et `origin` vaut `sdk`, `runtime` ou `demo`.
- Sans `origin`, un tenant normal voit tout sauf `demo`, et un tenant de démo ne voit que `demo`. Un `origin` explicite remplace ce comportement par défaut.
- Au niveau exécution, `provider` et `model` gardent les exécutions qui ont au moins un span `llm_call` correspondant. Les chiffres au niveau span lisent les spans à travers leur exécution : la fenêtre et les filtres d'exécution s'appliquent donc à l'exécution parente, et avec `provider` ou `model` il ne reste que les spans `llm_call` correspondants.
- Un `agent_id` d'un autre tenant donne des résultats vides avec un 200, jamais un 404.

Les réponses sont enveloppées dans `{"data": ...}`. Les montants sont des chaînes à 6 décimales, `"0.000000"` quand il n'y a rien. Les moyennes et les percentiles sont des flottants en millisecondes, null quand aucune ligne ne s'y prête. Les taux sont des flottants de 0 à 1, et les compteurs et les tokens sont des entiers.

`/analytics/overview` renvoie :
- `executions`, et `by_status` avec un compteur pour chacun de `PENDING`, `RUNNING`, `COMPLETED`, `FAILED` et `CANCELLED`.
- `success_rate` : COMPLETED / (COMPLETED + FAILED), null quand il n'y a ni l'un ni l'autre.
- `avg_duration_ms` et `p95_duration_ms`, sur les exécutions COMPLETED et FAILED qui ont une durée.
- `input_tokens`, `output_tokens`, `total_tokens`, `cost_usd` (la somme des coûts connus des exécutions) et `unknown_cost_executions` (les exécutions avec `cost_complete = false`).
- `top_agents` : 5 `{agent_id, name, executions}` au plus, par nombre d'exécutions décroissant, puis par `agent_id`.
- `errors` : 10 `{error_type, count}` au plus sur les exécutions FAILED, du plus fréquent au moins fréquent, puis par `error_type`.

`/analytics/timeseries` renvoie une liste de `{bucket_start, executions, failed, cost_usd, unknown_cost_executions, total_tokens}`, du plus ancien au plus récent.
- `bucket` vaut `hour`, `day` ou `week`. Par défaut, c'est `hour` pour une fenêtre de 2 jours au plus, `day` jusqu'à 90 jours et `week` au delà.
- Les intervalles sont découpés en UTC, donc un changement d'heure ne les décale jamais, et une semaine commence le lundi. Les intervalles aux deux bouts restent dans la liste même quand la fenêtre n'en couvre qu'une partie, et un intervalle sans exécution revient avec des zéros.
- Une fenêtre qui contient plus de 2000 intervalles reçoit un 422.

`/analytics/costs` renvoie :
- `cost_usd` et `unknown_cost_executions`.
- `by_agent` : 50 `{agent_id, name, cost_usd, executions}` au plus.
- `by_provider` : un `{provider, cost_usd, calls}` par provider, sans plafond.
- `by_model` : 50 `{provider, model, cost_usd, calls, unknown_cost_calls}` au plus. `unknown_cost_calls` compte les spans sans coût, y compris les spans `llm_call` qui ont seulement démarré.
- `unknown_price_share` : les spans `llm_call` avec `cost_source = unknown_model` divisés par les spans qui ont un `cost_source`, null quand il n'y en a aucun.
- Les trois listes sont triées par coût décroissant, puis par leurs clés (`by_model` par nombre d'appels décroissant, avant ses clés). Seuls les spans `llm_call` portent un coût, donc un coût sur un autre kind de span ne compte jamais.
- Sans `provider` ni `model`, `cost_usd` et `by_agent` additionnent les coûts des exécutions. Avec l'un des deux filtres, ils n'additionnent que le coût des spans `llm_call` correspondants, comme `by_provider` et `by_model`, et `by_agent[].executions` compte les exécutions qui ont un span correspondant. Overview et timeseries restent au niveau exécution : avec le même filtre, leur coût inclut aussi ce que les autres providers ont coûté dans ces exécutions, et il peut dépasser celui de la route costs.

`/analytics/latency` renvoie :
- `executions` : une liste `histogram` de `{le, count}` et `p50`, `p90`, `p95` et `p99`, sur les exécutions COMPLETED et FAILED qui ont une durée, le même ensemble que le `p95_duration_ms` d'overview. `le` prend les valeurs 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000 et 300000, puis null pour tout ce qui dépasse 300000. Chaque compteur couvre la tranche qui va de la borne précédente (exclue) à `le` (inclus) : les compteurs ne sont donc pas cumulés. Un filtre `status` à `PENDING`, `RUNNING` ou `CANCELLED` donne tous les compteurs à zéro et des percentiles null.
- `by_span_kind` : un `{kind, count, p50, p95, p99}` par kind de span, sur les spans qui ont une durée, trié par kind. Avec `provider` ou `model`, il ne reste que `llm_call`.

`/analytics/llm` renvoie au plus 100 `{provider, model, calls, errors, error_rate, input_tokens, output_tokens, total_tokens, avg_latency_ms, p95_latency_ms, cost_usd, unknown_cost_calls}` sur les spans `llm_call`, par nombre d'appels décroissant, puis par provider et modèle. `errors` compte les spans au statut `error`, `error_rate` vaut `errors / calls`, et `total_tokens` est la somme des tokens en entrée et en sortie.

Les analytics ont deux codes d'erreur propres :
- 503 `analytics_timeout` avec `Retry-After: 5`, quand une requête dépasse 3 s.
- 429 `analytics_busy` avec `Retry-After: 1`, quand 4 requêtes analytics du tenant sont déjà en cours, ou 8 dans le même processus d'API. Quand Redis est en panne, la limite par tenant laisse passer les requêtes, et la limite par processus s'applique toujours.

### Prix des modèles
| Méthode | Chemin | Accès | Notes |
| - | - | - | - |
| GET | /model-prices | viewer / read | La table des prix, des données de référence globales que tous les tenants lisent de la même façon. Lecture seule : aucune route ne l'écrit. Pagination par clé triée par `provider`, `model`, puis `effective_from` décroissant, `limit` de 1 à 200 (50 par défaut). Le curseur contient ces trois valeurs et accepte jusqu'à 2048 caractères, parce qu'il porte un nom de modèle. Filtres : `provider` (nettoyé des espaces, mis en minuscules et vérifié contre `^[a-z0-9][a-z0-9._-]{0,63}$`) et `model` (correspondance exacte, 1 à 128 caractères imprimables). Chaque élément a `id`, `provider`, `model`, `input_usd_per_mtok`, `output_usd_per_mtok` (USD par million de tokens, des chaînes à 6 décimales), `effective_from` et `source_note`. Un curseur ou un filtre invalide reçoit un 422, et une clé qui n'a que le scope `ingest` reçoit un 403. |

### Évaluations
| Méthode | Chemin | Accès |
| - | - | - |
| POST / GET | /evaluation-suites | member / viewer |
| GET / PATCH | /evaluation-suites/{id} | viewer / member |
| DELETE | /evaluation-suites/{id} | member. Archive la suite si elle a des exécutions d'évaluation, la supprime sinon. |
| POST | /evaluation-suites/{id}/runs | member. Body : filtre d'exécutions. Renvoie 202. |
| GET | /evaluations | viewer. Historique des exécutions d'évaluation. |
| GET | /evaluations/{run_id} | viewer. Résultats et synthèse. |
| GET | /evaluations/compare?run_a=&run_b= | viewer. Écarts par critère et par exécution. |
| GET | /evaluations/trends?suite_id=&criterion_key=&from=&to= | viewer. Évolution d'un critère dans le temps. |

### Alertes
| Méthode | Chemin | Accès |
| - | - | - |
| POST / GET | /alert-rules | admin / viewer |
| PATCH / DELETE | /alert-rules/{id} | admin |
| GET | /alerts | viewer. Historique des événements d'alerte avec le statut de notification. |
| POST | /alerts/{id}/read | viewer |

### Santé
| Méthode | Chemin | Accès |
| - | - | - |
| GET | /healthz, /readyz | public, ne renvoie aucune donnée |

Un opérateur crée l'environnement de démo avec une commande CLI, pas avec un endpoint HTTP (voir la [feuille de route](roadmap.md)).

## Ingestion

`POST /api/v1/ingest` (scope `ingest`) :

```json
{
  "items": [
    { "type": "execution", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "agent_name": "research-agent", "name": "nightly-run", "started_at": "2026-12-03T10:15:00Z",
      "input": {}, "metadata": { "environment": "dev" } },
    { "type": "span", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "span_id": "a1b2c3d4e5f60718", "parent_span_id": null,
      "kind": "llm_call", "name": "research_request",
      "phase": "start | end | point | complete",
      "start_time": "2026-12-03T10:15:00.123Z", "end_time": "2026-12-03T10:15:01.433Z",
      "status": "ok | error | unset", "attempt": 1,
      "input": {}, "output": {},
      "attributes": { "gen_ai.system": "anthropic", "gen_ai.request.model": "..." },
      "usage": { "input_tokens": 120, "output_tokens": 480, "cost_usd": null },
      "error": { "type": "TimeoutError", "message": "...", "stack": "..." } },
    { "type": "completion", "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "status": "COMPLETED", "ended_at": "2026-12-03T10:15:09Z", "output": {}, "error": null }
  ]
}
```

- La réponse est un 200 : `{ "accepted": 3, "rejected": [ { "index": 1, "code": "validation | unknown_execution | agent_inactive | already_terminal | too_large | agent_limit", "detail": "..." } ] }`. Les erreurs au niveau de la requête sont réservées à l'authentification (401/403), à la taille du body (413), au schéma de l'enveloppe (422 : `items` absent, ou plus de 500 éléments), à la limitation de débit (429) et à une attente de verrou de plus de 5 s (503).
- Codes de rejet : `validation` couvre les erreurs de schéma, un `agent_id` inconnu, un secret dans un nom, une clé ou un type d'erreur, un NUL dans les métadonnées ou les attributs, un span ou une complétion pour une exécution `runtime` ou `demo`, et un span qui change son kind vers ou depuis `llm_call`. `unknown_execution` : aucune exécution n'a ce `trace_id`. `agent_inactive` et `already_terminal` ont le même sens que sur les routes HTTP. `too_large` : l'exécution contient déjà 10000 spans et l'élément en ajouterait un nouveau. `agent_limit` : l'élément enregistrerait un agent au delà du plafond de 1000 agents. Pour une erreur de schéma, `detail` donne le chemin du champ et le type d'erreur, jamais la valeur soumise.
- Chaque élément exige `type` (`execution`, `span` ou `completion`) et `trace_id`. Les éléments sont traités dans l'ordre, chacun dans son propre savepoint : un élément est atomique, le lot ne l'est pas. Un élément `execution` a le body de `POST /executions` et est idempotent sur `trace_id` : un `trace_id` connu ne change rien. Les éléments `span` et `completion` désignent leur exécution par `trace_id` et sont rejetés avec `unknown_execution` si elle n'existe pas. Le SDK répète donc l'élément `execution` dans chaque lot qui porte cette trace. Un élément `completion` a le body de `/complete`.
- `phase` : `start` exige `start_time`, `end` exige `end_time`, `point` utilise `start_time` pour les deux, et `complete` porte les deux (`end_time` pas avant `start_time`), pour les opérations déjà terminées comme `trace.llm_call(latency_ms=...)`. Chaque phase doit inclure `kind` et `name`. Un événement `start` apporte son `start_time`, `parent_span_id`, `attempt`, `input` et `attributes` ; ses `end_time`, `status`, `output`, `usage` et `error` sont ignorés. `attempt` va de 1 à 32767. Les nombres de tokens sont des entiers de 0 à 100000000, et `cost_usd` est un nombre de 0 à 1000000 avec 6 décimales au plus. Les règles de fusion sont dans [database-schema.md](database-schema.md#règles-de-fusion-des-spans).
- Pour les spans `llm_call`, le serveur calcule le coût à partir de `model_prices` quand un prix s'applique, et ignore alors `usage.cost_usd`. Le coût du client n'est stocké que si aucun prix ne s'applique (`cost_source = client_reported`). Les règles de recherche sont dans [database-schema.md](database-schema.md#sémantique-des-coûts).
- `origin` n'est pas accepté ; le serveur fixe `sdk`. Les spans et les complétions envoyés à une exécution `runtime` ou `demo` sont rejetés (`validation`).
- Le serveur traite chaque valeur dans cet ordre : validation, refus des secrets dans les noms, les clés et les types d'erreur en clair, masquage (valeur complète), troncature, chiffrement, écriture. Le masquage couvre `input`, `output`, `metadata`, `attributes`, `error.message` et `error.stack`. Les clés d'attributs qui commencent par `agentops.` sont retirées, parce que seul le serveur les écrit : `agentops.redactions` (nombre par classe), `agentops.start_missing` et `agentops.truncated`.
- Un lot qui enregistre un nouveau nom d'agent prend le verrou de création d'agents du tenant avant de verrouiller une exécution, donc les lots qui enregistrent des agents pour un même tenant passent l'un après l'autre.
- Après chaque lot, le serveur recalcule les totaux de chaque exécution touchée dans la même transaction et met à jour `last_event_at`.
