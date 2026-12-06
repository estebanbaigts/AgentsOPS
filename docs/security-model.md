# Modèle de sécurité et modèle de menaces

Les traces d'exécution peuvent contenir des prompts, des sorties de modèle, des arguments d'outils, des identifiants collés par erreur et des données métier : AgentOps traite donc tout payload de trace comme confidentiel. Une suite de tests au vert ne prouve pas que le système est sûr. Les risques résiduels sont listés à la fin de ce document.

## Actifs

| Actif | Sensibilité |
| - | - |
| Payloads de trace (entrées, sorties, arguments d'outils, erreurs, stack traces) | Élevée : données client confidentielles |
| Clés d'API, jetons de rafraîchissement, mots de passe, jetons d'invitation | Critique |
| Identifiants des fournisseurs LLM (utilisés par le moteur d'exécution (runtime) côté serveur et par le juge) | Critique |
| Clé de chiffrement maîtresse, clé de signature JWT, peppers des clés d'API | Critique |
| Métadonnées des tenants, agrégats analytiques | Moyenne : restent confidentiels pour le tenant |
| Journal d'audit | Moyenne : c'est surtout l'intégrité qui compte |

## Acteurs et frontières de confiance

1. Internet → Caddy : non fiable. TLS uniquement, HTTP redirigé vers HTTPS, et les en-têtes de sécurité (HSTS en production, CSP stricte, `X-Content-Type-Options`, `frame-ancestors 'none'`) sont posés en bordure.
2. Caddy → API : réseau Docker interne. Les en-têtes `X-Forwarded-*` ne sont acceptés que s'ils viennent de l'adresse du proxy.
3. API / worker → Postgres / Redis : réseau interne, authentification par mot de passe, et aucun port publié par le fichier compose de production. Redis utilise `requirepass`, et les commandes dangereuses sont renommées ou désactivées. Pour l'usage local du SDK, le fichier compose de dev publie l'API sur `127.0.0.1:8000` uniquement.
4. SDK (hôte du client) → API : authentifié par clé d'API. Le contenu des payloads n'est pas fiable, il est donc validé, limité en taille et masqué.
5. Worker → fournisseurs LLM : trafic sortant vers une liste fixe d'URL de base de fournisseurs, tirée de la configuration serveur. Les tenants activent chaque fournisseur explicitement (`allowed_providers`, owner uniquement, audité). `llm_judge` envoie des payloads masqués au fournisseur du juge, et seulement si le tenant a autorisé ce fournisseur.
6. Navigateur : jamais considéré comme fiable pour l'autorisation. L'UI masque certaines actions uniquement pour des raisons d'ergonomie.

## Contrôles

### Authentification
- Mots de passe : Argon2id (`argon2-cffi`, au minimum m=19 MiB, t=2, p=1, réglé sur le matériel cible), rehaché automatiquement à la connexion quand les paramètres changent. Longueur de 12 à 128, vérifiée contre une liste de mots de passe courants. Le hachage tourne dans un exécuteur borné. Quand cet exécuteur est saturé, l'API renvoie 503 avec `Retry-After` au lieu d'allouer de la mémoire sans limite.
- Limitation des tentatives de connexion : 30 tentatives par minute par IP, 10 par 15 min par couple (email, IP) et 50 par 15 min par email, toutes IP confondues. Les trois compartiments sont vérifiés ensemble avant tout calcul Argon2, et un seul script Lua enregistre la tentative dans tous ou dans aucun : une tentative refusée par un compartiment n'entame donc pas les autres. Les clients IPv6 sont regroupés par /64 et les adresses IPv4 mappées sont traitées comme de l'IPv4, si bien qu'un client ne peut pas obtenir de nouveaux compartiments en changeant d'adresse dans son propre /64. Les clés Redis ne contiennent jamais d'email, seulement le SHA-256 de l'email normalisé. Il n'y a pas de verrouillage strict, ce qui empêche un tiers de bloquer l'accès de quelqu'un à son compte. Un email inconnu, un mauvais mot de passe, un utilisateur inactif et un `tenant_id` dont l'utilisateur n'est pas membre reçoivent le même 401 `invalid_credentials`, avec un temps de réponse similaire (un hash factice est vérifié).
- Jeton d'accès : JWT HS256 signé avec `AGENTOPS_JWT_SECRET` (≥ 32 octets, sinon le démarrage échoue), valide 15 min. Les claims sont `sub`, `tid`, `tv` (token_version), `jti`, `exp` et `iat`, sans rôle. À chaque requête, la dépendance d'authentification charge `users.is_active`, `token_version` et `memberships.role` pour `(sub, tid)`. Un cache Redis garde `(token_version, role)` par utilisateur et par tenant pendant 5 s, met aussi en cache un résultat négatif, et lit la base quand Redis est indisponible. Le cache est rempli avec `SET NX`. Le retrait d'un membre, le changement de rôle, le transfert de propriété, l'acceptation d'une invitation, la suppression du tenant, la déconnexion globale et le changement de mot de passe remplacent l'entrée par un marqueur `stale` pendant 5 s, et une lecture qui trouve ce marqueur lit la base sans mettre le résultat en cache. Une requête déjà en cours ne peut donc pas réécrire dans le cache un membership retiré. Une appartenance absente ou un utilisateur désactivé donne 401.
- Jeton de rafraîchissement : 256 bits aléatoires, stocké sous forme de hash SHA-256, durée de vie de 14 jours, usage unique. Le rafraîchissement verrouille d'abord la ligne de l'utilisateur (`SELECT ... FOR NO KEY UPDATE`), puis fait tourner le jeton. Il exige une appartenance toujours valide et un utilisateur actif, et révoque la famille si l'une des deux conditions manque. Présenter un jeton déjà remplacé par rotation révoque toute la famille et écrit un événement d'audit. Seule exception : le jeton immédiatement précédent présenté dans les 30 s (onglets concurrents ou requête rejouée), qui reçoit 409 sans révocation.
- Invalidation de session : la déconnexion révoque une famille ; la déconnexion globale (logout-all) et le changement de mot de passe incrémentent `token_version` et révoquent toutes les familles ; le changement de tenant révoque la famille courante ; le retrait d'un membre révoque les familles de ce tenant ; la suppression du tenant révoque toutes les familles du tenant. Chaque révocation pour un utilisateur prend le même verrou sur la ligne de l'utilisateur que le rafraîchissement avant de toucher aux jetons de rafraîchissement, et attrape donc aussi un rafraîchissement déjà en cours. La suppression du tenant se passe de ce verrou, car un rafraîchissement qui lui échappe échoue de toute façon sur le tenant supprimé. Le changement de mot de passe renvoie une nouvelle paire de jetons, ce qui garde l'appelant connecté. L'écriture finale de la connexion ne réussit que si `token_version` n'a pas changé pendant le calcul Argon2 : une connexion avec l'ancien mot de passe perd face à un changement de mot de passe simultané.
- Clés d'API : `aok_<prefix>_<secret>`, où `prefix` vaut `[a-z0-9]{8}` et `secret` fait 64 caractères hexadécimaux (256 bits). Le parsing utilise `split('_', 2)` avec une validation stricte. Les clés sont stockées sous la forme `HMAC-SHA256(pepper[pepper_version], prefix || ':' || secret)` et comparées en temps constant. Un hachage lent n'apporte rien pour des secrets aléatoires de 256 bits, et comme le pepper reste sur le serveur, un dump de la base seul ne permet pas de vérifier des tentatives. Les peppers sont versionnés : pendant une rotation, le pepper précédent reste accepté et la clé est rehachée à sa prochaine utilisation. La clé complète n'est affichée qu'une fois. Les clés gèrent l'expiration, la révocation, les scopes (`ingest`, `read`) et `last_used_at` (écrit au plus une fois par minute). Toutes les routes `/auth` refusent un bearer `aok_` avec un 403, routes publiques comprises.
- Invitations : une appartenance n'est créée que par un jeton d'invitation. Le jeton fait 256 bits, il est haché au repos, à usage unique, expire au bout de 7 jours et reste lié à l'email invité. La création d'une invitation renvoie la même réponse que l'email ait un compte ou non. Personne ne peut ainsi rattacher un utilisateur sans son accord, et le pré-détournement de compte (account pre-hijacking) devient impossible, car un attaquant qui a inscrit l'email de la victime ne reçoit jamais le jeton. Un admin invite au plus à son propre rôle, et jamais en tant qu'owner. Un jeton inconnu, révoqué, expiré ou déjà accepté, un email différent (comparé sans tenir compte de la casse) et un tenant supprimé reçoivent tous le même 404 `invitation_invalid` à l'acceptation : un jeton ne révèle donc rien sur son invitation. Les clés d'API ne peuvent pas accepter d'invitation. L'acceptation crée le membership via le rôle auth et ne change pas de tenant. Retirer un membre révoque toutes ses invitations en attente, et le rétrograder révoque celles dont le rôle dépasse le nouveau rôle : un admin rétrogradé ou retiré ne peut pas récupérer une place via une adresse qu'il contrôle. La création est limitée à 100 par heure par tenant et l'acceptation à 10 par 15 min par utilisateur.

### Autorisation
- RBAC : `viewer` (lecture), `member` (+ agents, exécutions, workflows, évaluations), `admin` (+ clés, invitations, membres ≤ son propre rôle, règles d'alerte, paramètres de rétention et de masquage), `owner` (+ gestion des owners, transfert de propriété, fournisseurs autorisés, quotas, suppression du tenant). Des dépendances FastAPI l'appliquent. Le rôle actuel de la cible et le nouveau rôle doivent tous deux être ≤ au rôle de l'appelant : seuls les owners modifient ou retirent une ligne owner, ou donnent le rôle owner, et le dernier owner ne peut être ni rétrogradé ni retiré (409 `last_owner`).
- Chaque changement de membership, transfert de propriété, modification des paramètres, suppression du tenant et création d'invitation verrouille la ligne du tenant (`SELECT ... FOR NO KEY UPDATE`) et relit le rôle de l'appelant sous ce verrou. Des rétrogradations concurrentes ne laissent donc jamais le tenant sans owner, et un appelant rétrogradé ou retiré pendant l'attente de la requête reçoit un 403.
- `tests/test_route_permissions.py` liste toutes les routes. Il échoue si une route n'a aucune dépendance `Authorize` (hors d'une liste publique explicite : `healthz`, `readyz`, register, login, refresh, le document OpenAPI et la documentation), si une route en a deux, ou si le `(min_role, scope)` d'une route diffère d'une table figée : une baisse de droits accidentelle fait donc aussi échouer le test. Les routes WebSocket et les sous-applications montées échouent en mode fermé. Un test de matrice de rôles parcourt rôle de l'appelant × rôle cible × nouveau rôle pour `PATCH /tenant/members/{user_id}`, et rôle de l'appelant × rôle cible pour `DELETE`.
- Les clés d'API ne peuvent ni créer ni modifier un agent, quels que soient leurs scopes (403).
- L'isolation des tenants repose sur trois couches :
  1. Le tenant provient uniquement de l'identifiant d'authentification, jamais d'une entrée client.
  2. Les services filtrent toujours par `tenant_id`.
  3. La RLS PostgreSQL (section suivante).
- Un ID inconnu ou appartenant à un autre tenant renvoie 404, si bien que les réponses ne révèlent rien sur l'existence d'une ressource. Les clients ne choisissent jamais les clés primaires. Leurs valeurs `trace_id` / `span_id` ne sont uniques qu'à l'intérieur de leur propre tenant, donc deux tenants ne peuvent pas entrer en collision.

### Rôles de base de données et sécurité au niveau des lignes
- `agentops_app` traite toutes les données des tenants. Il est soumis à `FORCE ROW LEVEL SECURITY`, et ses politiques utilisent `NULLIF(current_setting('app.tenant_id', true), '')::uuid`, de sorte qu'une session sans tenant voit zéro ligne. Un hook SQLAlchemy `after_begin` positionne le tenant avec `set_config('app.tenant_id', :tid, true)` (paramètre lié, local à la transaction). Chaque transaction est ainsi cloisonnée, y compris la deuxième transaction d'un service qui fait deux commits. Les connexions du pool exécutent `RESET ALL` quand elles y retournent ; `DISCARD ALL` casserait le cache de requêtes préparées d'asyncpg. Une règle Semgrep interdit `SET app.` au niveau de la session.
- `agentops_auth` gère les recherches qui doivent avoir lieu avant que le tenant soit connu : clé d'API par préfixe, jeton de rafraîchissement par hash, appartenances d'un utilisateur à la connexion et au changement de tenant, révocation des familles d'un utilisateur, recherche d'invitation, insertions d'audit avant tenant, et liste des ID de tenants pour les jobs du worker. Il est `BYPASSRLS`, mais ses droits ne couvrent que les tables d'identité, `INSERT` sur `audit_logs`, et sur `tenants` `SELECT (id, name, slug, is_demo, retention_days, deleted_at)` et `INSERT (id, name, slug)`, parce que l'inscription crée le tenant avant qu'un tenant soit défini et que `/auth/me` liste le nom des memberships. `refresh_tokens` a une RLS forcée sans aucune politique, donc seul ce rôle peut la lire. Il ne peut lire ni les traces, ni les payloads, ni les clés de chiffrement des données, ni les données analytiques. Il a son propre petit pool de connexions et n'est appelé que depuis `security/` et l'ordonnanceur du worker.
- `agentops_migrator` possède tous les objets et contourne la RLS (`BYPASSRLS`), car les tâches d'exploitation et la préparation des tests travaillent sur tous les tenants. L'API et le worker ne l'utilisent jamais.
- `agentops_app` ne peut pas lire `users.password_hash` (droits par colonne) et n'a que le droit `SELECT` sur `model_prices`.
- Les jobs du worker qui couvrent plusieurs tenants (évaluation des alertes, rétention, tâches de nettoyage (reapers)) listent les ID de tenants via `agentops_auth`, puis traitent chaque tenant dans sa propre transaction `agentops_app`.
- Limite : la RLS protège contre un filtre de tenant oublié, mais pas contre l'injection SQL, car du SQL injecté peut appeler `set_config` lui-même. Les requêtes paramétrées sont la seule défense contre l'injection SQL (SQLAlchemy Core/ORM, avec des champs de tri et de filtre dynamiques tirés d'enums).

### Masquage des données sensibles
Le masquage s'exécute dans `security/redaction` avant la troncature, le chiffrement, la persistance et la journalisation. Toute valeur de type JSON passe par ce pipeline :
1. Classification des champs structurés. Chaque clé est normalisée (`apiKey`, `api-key` et `API_KEY` deviennent tous `api_key`) puis découpée en segments sur `_ . -`. Une clé est sensible quand sa suite de segments correspond à une entrée de la liste de blocage (`password`, `passwd`, `secret`, `token`, `access_token`, `refresh_token`, `id_token`, `api_key`, `apikey`, `authorization`, `cookie`, `set_cookie`, `private_key`, `client_secret`, `iban`, `card_number`, `cvv`, `ssn`, `passport`, …). La correspondance porte uniquement sur des segments entiers : `token` correspond, mais ni `input_tokens` ni `token_count`. Une liste d'autorisation intégrée, que les tenants ne peuvent pas retirer (`gen_ai.usage.*`, `*_tokens`, `max_tokens`), protège les métriques de tokens. La valeur d'une clé sensible devient `"[REDACTED:<class>]"`, quel que soit son contenu. Les tenants peuvent ajouter des noms de clés à la liste de blocage comme à la liste d'autorisation ; la liste d'autorisation ne court-circuite que cette étape.
2. Des détecteurs validés s'exécutent sur chaque valeur de type chaîne. Ils couvrent les formats d'identifiants connus (OpenAI `sk-`, Anthropic `sk-ant-`, GitHub `ghp_`/`gho_`/`github_pat_`, AWS `AKIA`/`ASIA`, Slack `xox?-`, Stripe `sk_live_`/`rk_live_`, Google `AIza`, AgentOps `aok_`), les JWT (un en-tête `eyJ` qui se décode en JSON), `Bearer <token>` dans du texte, et les clés privées PEM (détectées sur le seul en-tête `BEGIN`, pour qu'un bloc tronqué soit quand même supprimé). Les IBAN sont confirmés par la somme de contrôle ISO 13616 mod-97 et les numéros de carte par l'algorithme de Luhn. Les chaînes à forte entropie situées près de mots qui évoquent un secret sont aussi détectées. Grâce aux sommes de contrôle, les faux positifs restent assez rares pour laisser ces détecteurs actifs par défaut.
3. Des détecteurs configurables pour les adresses email et les numéros de téléphone, désactivés par défaut et activables par tenant.
4. Des limites de profondeur et de taille totale. Les chaînes qui se parsent en JSON sont masquées récursivement.

Le masqueur renvoie des compteurs par classe, stockés dans `agentops.redactions` parmi les attributs du span : l'utilisateur voit que quelque chose a été retiré sans voir quoi. Le masquage couvre les entrées et sorties LLM, les arguments et résultats d'outils, l'entrée, la sortie et les métadonnées des exécutions, les messages d'exception et les stack traces, les attributs de span, les payloads de notification d'alerte et les enregistrements de logs.

### Configuration des agents
La `config` d'un agent est stockée en jsonb brut et affichée à tous les lecteurs du tenant, viewers et clés `read` compris. Elle est donc vérifiée à l'écriture et refusée plutôt que masquée :
- C'est un objet JSON de 16 KiB au plus (JSON UTF-8 compact) avec une profondeur d'imbrication de 8 au plus. Les clés font de 1 à 64 caractères imprimables, les chaînes ne doivent pas contenir de NUL, et NaN et Infinity sont refusés.
- Une clé ou une chaîne qui contient `://` ou commence par `www.` reçoit un 422 `config_url`.
- Le moteur de masquage tourne avec les paramètres de masquage du tenant, sur les valeurs comme sur les clés d'objet, et tout ce qu'il trouve donne un 422 `config_secret`.
- Les chaînes qui contiennent du JSON (un objet, un tableau ou une chaîne littérale) sont décodées et vérifiées elles aussi, ce qui attrape les URL et les secrets échappés. Le JSON contenu dans une chaîne ne doit pas répéter une clé (422), parce qu'une clé répétée cacherait une valeur précédente aux vérifications.
- Les erreurs ne renvoient jamais la valeur rejetée.

### Chiffrement au repos
- Hiérarchie de clés : la clé maîtresse (`AGENTOPS_MASTER_KEY`, 256 bits, avec un ID) enveloppe des clés de données par tenant (DEK) stockées dans `tenant_data_keys`, en AES-256-GCM avec l'AAD `(tenant_id, version, master_key_id)`.
- Sous-clés par valeur : chaque valeur est chiffrée avec `HKDF-SHA256(DEK, info = table ‖ column ‖ row_id)` comme clé et un nonce aléatoire de 96 bits. Une sous-clé chiffre au plus quelques valeurs, donc la limite GCM de 2^32 nonces aléatoires par clé n'est jamais atteinte, quel que soit le volume du tenant.
- AAD : `(format_version, tenant_id, table, column, row_id, dek_version)` préfixé par sa longueur. Un chiffré déplacé vers un autre tenant, une autre table, une autre colonne ou une autre ligne échoue au déchiffrement.
- En-tête de blob : `format_version ‖ dek_version ‖ nonce ‖ ciphertext+tag`. Le déchiffrement choisit la DEK d'après sa version.
- Rotation : de nouvelles versions de DEK sont créées selon un calendrier (tous les 90 jours par défaut), et les anciennes versions restent disponibles pour le déchiffrement. La rotation de la clé maîtresse ré-enveloppe toutes les DEK (CLI opérateur). Un job optionnel rechiffre les anciennes données avec la DEK courante.
- La suppression est traitée dans [database-schema.md](database-schema.md#rétention-et-suppression), y compris la réserve sur le WAL et les sauvegardes.
- Le chiffrement des volumes et des sauvegardes est à la charge de celui qui déploie, comme l'indique le guide de déploiement.

### Chiffrement en transit
Caddy termine TLS, avec des certificats automatiques en production et sa CA interne en local. Le SDK refuse le HTTP en clair, sauf vers des hôtes loopback. Le trafic Postgres et Redis reste sur le réseau Docker interne, et `sslmode=verify-full` est pris en charge pour les bases managées.

### Protection contre les abus
- La limitation de débit utilise une fenêtre glissante dans Redis, appliquée par un seul script Lua atomique. Les réponses 429 portent `Retry-After`. Les compartiments :

| Compartiment | Limite | Quand Redis est indisponible |
| - | - | - |
| Avant authentification, par IP (toutes les routes `/api/v1` sauf `healthz` et `readyz`) | 1200/min | ouvert |
| Inscription, par IP | 10/heure | fermé (503) |
| Connexion, par IP / par (email, IP) / par email | 30/min / 10 par 15 min / 50 par 15 min | fermé (503) |
| Rafraîchissement, par IP | 120/min | fermé (503) |
| Changement de mot de passe, par utilisateur | 5 par 15 min | fermé (503) |
| Création d'invitation, par tenant | 100/heure | fermé (503) |
| Acceptation d'invitation, par utilisateur | 10 par 15 min | fermé (503) |
| Par principal : utilisateur / clé d'API | 600/min / 1200/min | ouvert |

- Limites de taille : 1 MiB par corps de requête, 500 éléments par lot d'ingestion, une limite de profondeur JSON, et un plafond de 256 KiB par champ appliqué après masquage.
- Les champs texte (noms, emails, clés de masquage, modèles des agents, filtre `action` des journaux d'audit) refusent les caractères de contrôle C0 et C1, les séparateurs de ligne et de paragraphe et les surcharges bidi. La description d'un agent suit la même règle, mais accepte les retours à la ligne et les tabulations.
- Les ressources partagées sont protégées par `statement_timeout`, des limites de concurrence par tenant sur l'analytique, des plages analytiques bornées et des quotas du moteur d'exécution (runtime) : exécutions concurrentes, tokens par jour, coût par jour.
- Les messages Celery ne transportent que des ID, et les payloads restent masqués et chiffrés dans Postgres. Le result backend est désactivé, le sérialiseur n'accepte que du JSON, et les arguments des tâches n'apparaissent pas dans les logs.
- Le frontend s'appuie sur l'échappement de React, n'utilise jamais `dangerouslySetInnerHTML` pour le contenu des traces, pose une CSP stricte et affiche les payloads JSON en texte brut.

### Journalisation et audit
- Les logs sont au format JSON de structlog. Tous les loggers stdlib (uvicorn, celery, httpx, sqlalchemy) passent par le `ProcessorFormatter` de structlog, avec l'ordre de processeurs `… → redaction → JSONRenderer`. Un log de middleware sans les valeurs de la query string remplace l'access log d'Uvicorn. Les engines SQLAlchemy utilisent `hide_parameters=True`. L'en-tête `Authorization`, les cookies et les corps de requête ne sont jamais journalisés.
- Événements d'audit : inscription, connexion réussie ou échouée, réutilisation de jeton de rafraîchissement détectée, déconnexion et déconnexion globale, changement de mot de passe, changement de tenant, création, acceptation et révocation d'invitation, changements de membres et de rôles, transfert de propriété, création et révocation de clé d'API, changements d'agents, modification des paramètres du tenant (rétention, masquage, fournisseurs, quotas), suppression d'exécution et de tenant, passages du job de rétention, génération des données de démo. En fonctionnement, la table d'audit est en insertion seule.
- Les actions liées aux tenants sont `member.role_changed`, `member.removed`, `tenant.ownership_transferred`, `tenant.settings_updated` (avec les nouvelles valeurs, écrit seulement quand une valeur change), `tenant.deleted`, `invitation.created`, `invitation.accepted` et `invitation.revoked`. Les admins lisent les lignes de leur tenant via `GET /audit-logs`, et la RLS cache les lignes de tous les autres tenants.
- Les actions liées aux agents sont `agent.created`, `agent.updated` (seulement le nom des champs modifiés, jamais le contenu de la config), `agent.activated` et `agent.deactivated`.
- `auth.tenant.switched` n'enregistre pas l'id du tenant précédent, car les admins du tenant cible peuvent lire la ligne via `/audit-logs`.
- Une connexion échouée est écrite sous `auth.login.failed` avec un tenant NULL et une raison : `unknown_email`, `wrong_password`, `inactive`, `not_a_member`, `no_active_tenant` ou `stale_password`. L'email n'est jamais stocké. Quand l'email existe, la cible est l'id de l'utilisateur.

### Infrastructure et chaîne d'approvisionnement
- Les conteneurs tournent en non-root avec `no-new-privileges`, toutes les capabilities retirées, et un système de fichiers racine en lecture seule quand c'est faisable.
- Les images de base sont épinglées par digest. Les dépendances Python sont verrouillées par hash avec `uv.lock`, et npm utilise un lockfile.
- La CI exécute `pip-audit`, `npm audit`, Bandit et Semgrep, et Dependabot est configuré.
- Les secrets viennent uniquement de l'environnement ou des Docker secrets. `.env.example` ne contient que des valeurs factices, et `.env` est ignoré par git. En mode production, l'application refuse de démarrer si un secret garde sa valeur par défaut, est trop court ou manque.
- Les GitHub Actions utilisent des `permissions:` réduites au strict nécessaire et des SHA d'actions épinglés, et n'affichent jamais de secrets.

## Synthèse STRIDE

| Menace | Exemple | Contrôle |
| - | - | - |
| Usurpation (Spoofing) | Clé d'API volée | Scopes, révocation, expiration, limites de débit, `last_used_at`, audit |
| Usurpation (Spoofing) | Jeton de rafraîchissement volé | La rotation avec détection de réutilisation révoque la famille |
| Usurpation (Spoofing) | Pré-détournement de compte | Jetons d'invitation liés à l'email, transmis hors bande |
| Altération (Tampering) | Chiffré échangé entre lignes ou entre tenants | AEAD avec AAD liée à la ligne |
| Altération (Tampering) | Le SDK envoie un tenant ou une origine falsifiés | Le tenant vient de la clé ; l'origine est fixée par le serveur |
| Répudiation (Repudiation) | « Je n'ai pas révoqué cette clé » | Journal d'audit en insertion seule |
| Divulgation d'information | IDOR sur `/executions/{id}` | RLS, filtre dans le service, 404 |
| Divulgation d'information | Secrets dans les prompts | Masquage avant persistance, chiffrement au repos |
| Divulgation d'information | Secrets dans les logs ou les erreurs | Masquage des logs, erreurs de validation purgées de l'entrée, `hide_parameters` |
| Divulgation d'information | Payloads envoyés à un LLM juge | Activation explicite par fournisseur côté tenant, entrée masquée |
| Déni de service | Rafales de connexions, lots énormes, requêtes analytiques lourdes | Limites avant authentification, hachage borné, plafonds de taille, timeouts de requête, quotas |
| Élévation de privilèges | Un admin rétrograde un owner | Règles rôle ≤ appelant ; les lignes owner ne sont modifiées que par des owners |
| Élévation de privilèges | Un membre retiré garde l'accès | Rôle chargé à chaque requête ; le rafraîchissement exige l'appartenance |

## Jalons de revue de sécurité

Chaque phase a un document de revue dans `docs/reviews/`. Il couvre les jalons atteints pendant la phase et les tests ciblés correspondants :

1. Authentification terminée (Phase 2)
2. Introduction des clés d'API (Phase 2)
3. Persistance des traces d'exécution : masquage et chiffrement (Phase 2)
4. Activation du multi-tenant : RLS et tests d'isolation (Phase 2)
5. Intégrations LLM externes (Phase 3)
6. Déploiement en production (Phase 7), avec un scan de base OWASP ZAP contre la stack en fonctionnement

Un constat critique bloque la phase.

## Limites connues et risques résiduels

- Le masquage est heuristique. Un secret dans un format non reconnu, au milieu de texte libre, peut quand même être stocké (chiffré). Les utilisateurs ne doivent pas envoyer de secrets à leurs agents.
- La clé maîtresse réside dans l'environnement du processus : un hôte API ou worker compromis peut déchiffrer les données. L'intégration d'un KMS viendra plus tard.
- Les membres de rôle `viewer` voient les payloads déchiffrés, faute de permissions au niveau des champs pour l'instant.
- Quand Redis est indisponible, la limitation de débit échoue en mode fermé sur les compartiments d'authentification (503 `rate_limiter_unavailable`) et en mode ouvert sur les compartiments avant authentification et par principal, pour ne pas perdre de télémétrie.
- Le masquage côté SDK s'exécute dans le processus du client, et le serveur ne peut pas l'imposer.
- L'inscription révèle si un email a déjà un compte (409). Les limites de débit atténuent ce point ; le correctif (vérification de l'email) nécessite une infrastructure d'envoi d'emails.
- Les données supprimées peuvent persister dans le WAL et les sauvegardes jusqu'à leur expiration.
- Le contenu évalué peut influencer les scores des évaluations faites par un modèle.
- Par défaut, le hachage des mots de passe exécute un seul Argon2 à la fois par processus (`configure_hashing_concurrency` n'est pas encore relié à un paramètre). Un processus traite donc environ 20 connexions par seconde avant de répondre 503. Ce réglage se fera au déploiement (Phase 7).
- Cache des principals : le marqueur `stale` dure 5 s, donc une lecture du cache qui reste en cours plus longtemps peut encore réécrire l'ancien état. La déconnexion globale et le changement de mot de passe ne marquent que les clés de cache qui existent au moment où ils s'exécutent : une lecture en cours pour un tenant qui n'a pas encore de clé peut mettre en cache l'ancien `token_version` jusqu'à 5 s, ce qui reste dans les quelques secondes que le cache tolère déjà.
- Un préfixe de clé d'API inconnu est refusé un peu plus vite qu'un préfixe connu avec un mauvais secret. L'espace des préfixes est de 36^8 et le secret fait 256 bits, donc cet écart de temps n'aide pas à deviner une clé.
- Une connexion correcte qui chevauche une déconnexion globale du même utilisateur reçoit un 401 et doit être relancée.
- Une invitation acceptée juste avant le retrait de son invitant garde son rôle, car l'acceptation a été validée en premier.
- La suppression d'un tenant ne fait que marquer le tenant et révoquer ses sessions. La tâche de purge et le crypto-effacement arrivent avec le worker et `tenant_data_keys`.
- La liste des fournisseurs (`mock`, `openai`, `anthropic`) est une constante du code jusqu'à ce que la Phase 3 déplace les fournisseurs dans la configuration.
- La config des agents passe par le même moteur de masquage heuristique : un secret dans un format inconnu peut donc quand même être stocké dans `config` et affiché à tous les lecteurs du tenant. Le JSON contenu dans une chaîne de la config qui répète une clé est toujours refusé, même quand la répétition est sans danger.
- CORS n'est pas encore configuré (phase frontend), et la défense CSRF de `/auth/refresh` en dépend.
