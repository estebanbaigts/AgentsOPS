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
- Les erreurs de validation ne renvoient jamais la valeur soumise (les champs pydantic `input`, `ctx` et `url` sont retirés).
- Les champs texte (noms, emails, clés de masquage, filtre `action` des journaux d'audit) refusent avec un 422 les caractères de contrôle C0 et C1, les séparateurs de ligne et de paragraphe et les surcharges bidi.
- Une ressource d'un autre tenant et une ressource inexistante renvoient toutes deux 404, jamais 403, ce qui empêche de sonder les ID. Un 403 signifie que la ressource vous appartient, mais que votre rôle ou votre scope n'autorise pas l'action.
- Les réponses 429 incluent `Retry-After`.

Les filtres temporels sont `from` et `to`, en ISO-8601 avec fuseau horaire. La plage maximale est de 366 jours pour les requêtes au niveau des exécutions, et de 90 jours pour les analytics au niveau des spans et pour le tri par durée ou par coût.

Limites : le body de la requête fait au plus 1 MiB (413 sinon), un lot d'ingestion contient au plus 500 éléments, et un champ de payload fait au plus 256 KiB. Les valeurs plus grandes passent d'abord par le masquage, puis sont tronquées avec un marqueur `"agentops.truncated": true`.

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
| POST | /agents | member. Body : `name` (1 à 100 caractères), `description` facultative (2000 caractères au plus, retours à la ligne et tabulations acceptés), `provider`, `model` (1 à 128 caractères imprimables) et `config` (un objet JSON, `{}` par défaut). Crée l'agent avec `source = ui` et `status = active` et renvoie 201 avec l'élément. Un nom déjà utilisé dans le tenant reçoit un 409 `agent_name_taken`. |
| GET | /agents | viewer / read. Pagination par clé, triée par `created_at` puis `id`, en ordre décroissant. Filtres : `status`, `provider`, `source`, `q` (un préfixe du nom pris littéralement et sensible à la casse : `%` et `_` ne correspondent qu'à eux-mêmes). Chaque élément contient `id`, `name`, `description`, `source`, `provider`, `model`, `status`, `config`, `created_at` et `updated_at`. |
| GET | /agents/{agent_id} | viewer / read. Renvoie l'élément. Un agent inconnu ou d'un autre tenant reçoit un 404. |
| PATCH | /agents/{agent_id} | member. Champs : `name`, `description`, `provider`, `model`, `config`. Un `description`, `provider` ou `model` à null l'efface, alors que `name` et `config` ne peuvent pas être null. `status` et `source` ne se modifient pas par PATCH, et les champs inconnus reçoivent un 422. `config` remplace l'objet stocké en entier. Les valeurs sont comparées telles que jsonb les stocke : `true`, `1` et `1.0` comptent comme des changements, et un nombre que jsonb réécrit (`1e20`, `-0.0`) non. Seuls les champs dont la valeur change sont écrits et audités : un PATCH qui ne change rien n'écrit rien. Un nom déjà utilisé reçoit un 409 `agent_name_taken`. Renvoie 200 avec l'élément. |
| POST | /agents/{agent_id}/activate, /deactivate | member. Idempotent : un agent déjà dans ce statut est renvoyé tel quel, sans ligne d'audit. Renvoie 200 avec l'élément. |

Les clés d'API ne peuvent ni créer ni modifier un agent : chaque mutation ci-dessus répond 403 à une clé d'API, quels que soient ses scopes.

`provider` est descriptif. Il est nettoyé des espaces, mis en minuscules et doit correspondre à `^[a-z0-9][a-z0-9._-]{0,63}$`. Il n'est pas vérifié par rapport aux `allowed_providers` du tenant, qui encadrent les appels LLM côté serveur de la Phase 3.

`config` est un objet JSON de 16 KiB au plus (JSON UTF-8 compact) avec une profondeur d'imbrication de 8 au plus. Les clés font de 1 à 64 caractères imprimables, les chaînes ne doivent pas contenir de NUL, et NaN et Infinity sont refusés (422). Une clé ou une chaîne qui contient `://` ou commence par `www.` reçoit un 422 `config_url`. Quand le moteur de masquage, lancé avec la `redaction_config` du tenant, trouve quoi que ce soit dans une clé ou une valeur, la requête reçoit un 422 `config_secret`. Les chaînes qui contiennent du JSON (un objet, un tableau ou une chaîne littérale) sont décodées et vérifiées de la même façon, ce qui attrape une URL ou un secret échappé. Le JSON contenu dans une chaîne ne doit pas répéter une clé (422), parce qu'une clé répétée cacherait une valeur précédente aux vérifications. Les erreurs ne renvoient jamais la valeur rejetée.

Les statistiques calculées (exécutions, taux de succès, dernière exécution, latence, coût) ne sont pas encore renvoyées. Elles arrivent avec l'étape des exécutions, parce que la table `executions` n'existe pas encore.

### Exécutions et traces
| Méthode | Chemin | Accès | Notes |
| - | - | - | - |
| POST | /executions | member / ingest | Création. Body : `trace_id`, `agent_name` ou `agent_id`, `name?`, `input?`, `metadata?`, `started_at?`. Crée l'exécution en RUNNING avec `origin = sdk`. Rejouer le même `trace_id` renvoie 200 avec la ligne existante. Un `agent_name` inconnu enregistre automatiquement un agent (`source = sdk`). Un agent inactif renvoie 409 `agent_inactive`, pour les nouvelles exécutions uniquement. |
| GET | /executions | viewer / read | Filtres : `agent_id`, `status`, `origin`, `provider`, `model` (l'exécution a un span `llm_call` correspondant), `from`, `to`, `min_duration_ms`, `has_error` (= FAILED), `metadata` (inclusion JSON), `q` (préfixe du nom). Tri : `created_at` (par défaut), `duration_ms`, `cost_usd`. |
| GET | /executions/{id} | viewer / read | Inclut l'entrée et la sortie déchiffrées. |
| GET | /executions/{id}/events | viewer / read | Spans sous forme de liste plate, triés par heure de début. |
| GET | /executions/{id}/trace | viewer / read | Arbre des spans enraciné sur l'exécution, avec des totaux par kind. |
| POST | /executions/{id}/events | member / ingest | Lot d'événements de span, avec la même sémantique par élément que `/ingest`. |
| POST | /executions/{id}/complete | member / ingest | `status ∈ {COMPLETED, FAILED, CANCELLED}`, plus la sortie ou l'erreur. Renvoyer le même statut terminal renvoie 200 (sans effet), et un statut différent renvoie 409 `already_terminal`. |
| POST | /executions/{id}/cancel | member | Chemin utilisé par l'UI et le moteur d'exécution (runtime). |
| DELETE | /executions/{id} | admin | Audité. |
| POST | /ingest | ingest | Endpoint de lot du SDK. Voir plus bas. |

### Moteur d'exécution (runtime)
| Méthode | Chemin | Accès |
| - | - | - |
| POST / GET | /agents/{agent_id}/workflows | member / viewer. POST crée une nouvelle version immuable. |
| GET | /workflows/{id} | viewer |
| POST | /workflows/{id}/runs | member. Vérification du quota, puis 202 avec l'id de l'exécution (PENDING, mise en file après le commit). |

### Monitoring LLM et analytics
Tous ces endpoints acceptent les filtres communs `from`, `to`, `agent_id`, `provider`, `model`, `status`, `origin`.
| Méthode | Chemin | Renvoie |
| - | - | - |
| GET | /analytics/overview | totaux, taux de succès (exécutions terminées uniquement), latence moyenne/p95, tokens, coût + `unknown_cost_executions`, agents les plus actifs, répartition des erreurs par `error_type` |
| GET | /analytics/timeseries | exécutions, échecs, coût, tokens par intervalle |
| GET | /analytics/costs | coût par agent / provider / modèle, part au prix inconnu |
| GET | /analytics/latency | histogramme et percentiles, global et par kind de span |
| GET | /analytics/llm | par provider/modèle : appels, taux d'erreur, tokens en entrée/sortie/total, latence, coût |
| GET | /model-prices | table des prix (lecture seule) |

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

- La réponse est un 200 : `{ "accepted": 3, "rejected": [ { "index": 1, "code": "validation | unknown_execution | agent_inactive | already_terminal | too_large", "detail": "..." } ] }`. Les erreurs au niveau de la requête sont réservées à l'authentification (401/403), à la taille du body (413), au schéma de l'enveloppe (422) et à la limitation de débit (429).
- Les éléments sont traités dans l'ordre. Chaque élément est atomique, le lot ne l'est pas. Un élément `execution` est un upsert idempotent indexé par `trace_id`. Les éléments `span` et `completion` désignent leur exécution par `trace_id` et sont rejetés avec `unknown_execution` si elle n'existe pas. Le SDK répète donc l'élément `execution` dans chaque lot qui porte cette trace.
- `phase` : `start` exige `start_time`, `end` exige `end_time`, `point` utilise `start_time` pour les deux, et `complete` porte les deux, pour les opérations déjà terminées comme `trace.llm_call(latency_ms=...)`. Chaque phase doit inclure `kind` et `name`. Les règles de fusion sont dans [database-schema.md](database-schema.md#règles-de-fusion-des-spans).
- `origin` n'est pas accepté ; le serveur fixe `sdk`. Les spans envoyés à une exécution `runtime` ou `demo` sont rejetés (`validation`).
- Le serveur traite chaque valeur dans cet ordre : validation → masquage (valeur complète) → troncature → chiffrement → écriture. Le masquage couvre `input`, `output`, `metadata`, `attributes`, `error.message` et `error.stack`.
- Après chaque lot, le serveur recalcule les totaux de chaque exécution touchée dans la même transaction et met à jour `last_event_at`.
