# AgentOps : spécification produit et architecture système

Statut : phase 1, révisée après la revue d'architecture (voir [reviews/phase-1-architecture-review.md](reviews/phase-1-architecture-review.md)) et validée. La phase 2 implémente le socle du backend : identité, tenants, agents et le côté sdk des exécutions ; le reste arrive dans les phases suivantes, comme le note [DEVLOG.md](DEVLOG.md). La phase 4 construit le SDK Python dans son propre package, dans `sdk/` : le cœur (étape 1) et le transport (étape 2) sont faits, et l'étape 3 lance les tests d'intégration contre un vrai serveur uvicorn, donc la phase 4 est terminée (voir [sdk-design.md](sdk-design.md)).

## 1. Spécification produit

AgentOps est une plateforme d'observabilité et de fiabilité pour agents IA. Elle répond à quatre questions d'une équipe d'ingénierie :

1. Qu'a fait mon agent ? La trace complète d'une exécution : appels LLM, appels d'outils, décisions, nouvelles tentatives et erreurs, avec la structure parent/enfant et les temps.
2. Combien cela a-t-il coûté ? Les tokens et le coût estimé en USD par appel, par exécution, par agent et par modèle, dans le temps.
3. Où et pourquoi cela échoue-t-il ? La répartition des erreurs, les étapes en échec, les stack traces, les latences aberrantes et des alertes sur seuils.
4. Est-ce que cela s'améliore ou se dégrade ? Des évaluations (tests déterministes et jugements par modèle clairement étiquetés) comparées entre exécutions et dans le temps.

### Personas

| Persona | Besoins |
| - | - |
| Développeur d'agent | Instrumenter un agent en quelques lignes de SDK, déboguer pas à pas une exécution en échec. |
| Responsable d'équipe / SRE | Tableaux de bord, alertes sur le taux d'échec, la latence ou le coût, historique des incidents. |
| Administrateur de l'organisation | Utilisateurs, rôles, clés d'API, politique de rétention et de masquage. |

### Sources de données (origines)

Chaque exécution porte une `origin` explicite, affichée dans l'interface et filtrable partout. C'est le serveur qui fixe l'origine ; il ne l'accepte jamais d'un client.

| Origine | Produite par | Signification |
| - | - | - |
| `sdk` | API d'ingestion (SDK ou appels directs) | Exécutions des agents du client. Toutes les routes d'ingestion imposent cette valeur. |
| `runtime` | Moteur d'exécution (runtime) AgentOps | Workflows déclaratifs côté serveur (aucun code arbitraire). |
| `demo` | Moteur de simulation déterministe | Données synthétiques, écrites uniquement dans un tenant marqué `is_demo`. Dans ce tenant, l'interface affiche en permanence un bandeau « Données de démo » et un badge d'origine sur chaque exécution. |

### Critère d'acceptation : le parcours final

La v1 est terminée quand un test de bout en bout automatisé, lancé contre `docker compose`, réussit ces étapes dans l'ordre :

1. Démarrer la stack.
2. Créer un compte.
3. Enregistrer un agent.
4. Instrumenter un script avec le SDK.
5. Lancer un workflow du moteur d'exécution.
6. Inspecter l'arbre de trace et chaque span.
7. Lire les tokens, la latence et le coût.
8. Lancer une suite d'évaluation.
9. Retrouver les exécutions en échec.
10. Créer une règle d'alerte et la voir se déclencher.

Le tableau « Statut » du README ne mentionne une fonctionnalité qu'une fois celle-ci validée.

### Hors périmètre de la v1 (explicitement)

- L'exécution sur le serveur de code fourni par l'utilisateur.
- L'instrumentation automatique de frameworks d'agents quelconques (voir [sdk-design.md](sdk-design.md) pour ce qui est automatique et ce qui est explicite).
- La recherche dans les payloads chiffrés (compromis T4).
- L'envoi d'e-mails, le SSO/SAML, la facturation.
- Les éléments de la liste des extensions de la feuille de route (notifications par webhook, export OTLP, wrappers de clients dans le SDK, règles de masquage par regex définies par le tenant, analyse du chemin critique).

## 2. Architecture système

Le système est un monolithe modulaire accompagné d'un processus worker, sans microservices. L'image de l'API et celle du worker sont construites à partir du même code : la logique métier n'existe qu'à un seul endroit.

```mermaid
flowchart LR
  subgraph Client side
    SDK[Python SDK<br/>agentops]
    UI[Web UI<br/>React + Vite]
  end

  subgraph Edge
    PROXY[Caddy<br/>TLS termination]
  end

  subgraph AgentOps backend - one codebase
    API[FastAPI app<br/>api/v1 routers]
    SEC[Security layer<br/>authn, authz, redaction,<br/>encryption, rate limit, audit]
    SVC[Service layer<br/>agents, executions, ingestion,<br/>analytics, evaluations, alerts]
    RT[Execution runtime<br/>declarative workflows]
    PROV[LLM providers<br/>openai, anthropic, mock]
    WK[Celery worker + beat<br/>runtime runs, evaluations,<br/>alert eval, reapers, retention]
  end

  subgraph Data - private network only
    PG[(PostgreSQL 16<br/>RLS enabled)]
    RD[(Redis 7<br/>broker, rate limits, caches)]
  end

  SDK ==>|HTTPS + API key| PROXY
  UI ==>|HTTPS + JWT| PROXY
  PROXY ==> API
  API ==> SEC ==> SVC
  SVC ==> PG
  SVC ==>|enqueue ids only| RD
  WK ==>|consume| RD
  WK ==> SVC
  SVC ==> RT ==> PROV
  SEC ==> RD
```

### Organisation des modules du backend

```
backend/src/agentops_server/
  core/          config (pydantic-settings), logs (structlog JSON), erreurs, ids, horloge
  db/            engines (rôles app + auth), session scopée au tenant, modèle de base, migrations alembic
  security/      mots de passe (argon2id), jetons (JWT + rotation des refresh), api_keys,
                 crypto (chiffrement par enveloppe), redaction/, rate_limit, audit, rbac
  domain/        logique pure, sans I/O : machine à états des exécutions, règles de fusion des spans,
                 calcul des coûts, évaluateurs, évaluation des règles d'alerte, construction de l'arbre de trace
  modules/
    auth/        inscription, connexion, refresh, invitations
    tenants/     membres, rôles, paramètres (rétention, masquage, fournisseurs autorisés)
    agents/
    executions/  exécutions + spans (traces), ingestion
    llm/         abstraction des fournisseurs + tarifs
    runtime/     définitions de workflows, lancements, runner (timeouts, nouvelles tentatives, annulation),
                 quotas, file des lancements, tâches de nettoyage du runtime
    analytics/
    evaluations/
    alerts/
    demo/        moteur de simulation déterministe
  worker/        app celery, pont asyncio, wrappers de tâches (minces : appellent les services), planning beat
  cli.py         commandes d'exploitation (seed de démo, rotation des clés)
  main.py        factory de l'app, middlewares, gestionnaires d'exceptions
```

Règles :
- Les routers ne font que du HTTP : ils parsent, autorisent via une dépendance, appellent un service et mettent en forme la réponse.
- Les services portent les transactions et l'orchestration. Ils reçoivent un `TenantContext` et ne lisent jamais le tenant dans le payload.
- Les fonctions du domaine sont pures et concentrent l'essentiel des tests unitaires.
- Les tâches Celery sont de simples wrappers. Elles ne reçoivent que des IDs, ouvrent une session scopée au tenant et appellent les mêmes services que l'API.

### Cycle de vie d'une requête

1. Caddy termine le TLS et transmet à uvicorn, dont le paramètre `forwarded_allow_ips` ne fait confiance qu'au proxy.
2. Middlewares : ID de requête, limite de taille du corps, limitation de débit avant authentification par IP cliente, et journal d'accès structuré (masqué, sans les valeurs de la query string).
3. La dépendance d'authentification résout le principal (JWT utilisateur ou clé d'API) via le rôle auth (voir [security-model.md](security-model.md#rôles-de-base-de-données-et-sécurité-au-niveau-des-lignes)), puis charge le rôle courant de l'appelant depuis `memberships` (cache Redis court, invalidé à chaque changement). Le JWT ne contient aucun rôle.
4. Limitation de débit par principal (Redis).
5. La session de base scopée au tenant fixe `app.tenant_id` avec `set_config(..., true)` au début de chaque transaction (hook SQLAlchemy `after_begin`, paramètres liés), si bien que la RLS s'applique même quand un service committe plusieurs fois. Les connexions sont réinitialisées à leur retour dans le pool.
6. Le service s'exécute. Un gestionnaire d'exceptions unique traduit les erreurs du domaine en réponses problem RFC 7807.

### Worker

Le worker existe depuis l'étape 4 de la Phase 3 (`backend/src/agentops_server/worker/`, Celery 5.7 avec le transport Redis). Il exécute les lancements de workflows que l'API met en file, ainsi que deux tâches planifiées : la tâche de nettoyage des exécutions abandonnées et, depuis l'étape 5b, celle du runtime.

`create_celery(settings)`, dans `worker/app.py`, construit l'app. L'attribut de module `app` n'est construit qu'au premier accès : `-A agentops_server.worker.app` fonctionne, et importer le module ne demande aucun paramètre. Sans `AGENTOPS_CELERY_BROKER_URL`, le worker et beat s'arrêtent au démarrage avec `RuntimeError: AGENTOPS_CELERY_BROKER_URL is not set: the worker needs a broker`. Les paramètres Celery :

| Paramètre | Valeur | Effet |
| - | - | - |
| `result_backend`, `task_ignore_result` | `None`, `True` | Aucun résultat n'est stocké, donc aucune valeur de retour n'arrive dans Redis. |
| `task_serializer`, `result_serializer`, `accept_content` | `json`, `json`, `["json"]` | Pickle et tous les autres formats sont refusés. |
| `task_acks_late`, `task_reject_on_worker_lost` | `True`, `True` | Un message est acquitté après l'exécution de sa tâche, et retourne dans la file si le processus du worker meurt. |
| `worker_prefetch_multiplier` | `1` | Chaque processus du worker réserve un seul message à la fois. |
| `broker_connection_retry_on_startup` | `True` | Au démarrage, le worker réessaie de joindre le broker au lieu de s'arrêter. |
| `worker_hijack_root_logger` | `False` | Celery laisse le logger racine à `core/logging`. |
| `timezone`, `enable_utc` | `UTC`, `True` | Les plannings tournent en UTC. |
| `imports` | `agentops_server.worker.app` | Sur macOS, billiard démarre les processus enfants du pool comme des interpréteurs neufs, et cet import leur apporte le receiver de logs et les tâches. Sous Linux, les enfants créés par fork héritent de toute façon des deux. |

Un receiver sur `signals.setup_logging` appelle `configure_worker_logging`, qui lance `configure_logging` puis ajoute le filtre `hide_task_data` : Celery n'installe jamais ses propres handlers, et chaque enregistrement Celery passe par le même masquage que l'API. Ce filtre vit dans `worker/app.py`, donc le processus de l'API n'importe jamais Celery. Il garde hors des logs les arguments et les résultats des tâches, ainsi que le contenu des messages rejetés (le détail est dans [security-model.md](security-model.md#journalisation-et-audit)).

Le pont, `run(coro_factory, *, llm=False)` dans `worker/bridge.py`, donne à chaque tâche une boucle d'événements neuve via `asyncio.run`. Dans cette boucle, la coroutine lit `get_settings()`, ouvre une `Database` avec `NullPool`, ne construit le registre LLM que si `llm=True`, et passe le tout à la tâche dans un `Resources(settings, db, llm)` gelé. Dans le `finally`, elle ferme le registre puis libère les engines. Les engines et les clients HTTP sont liés à la boucle qui les a ouverts, donc rien ne survit à une exécution. `Database` accepte un `poolclass` facultatif, et l'API garde ses engines avec pool. Un test lance deux tâches eager à la suite dans le même processus et échoue sur tout avertissement "different loop", de ressource non fermée, de coroutine jamais attendue ou d'objet détruit. Un autre vérifie que les deux engines utilisent `NullPool`, que les deux exécutions libèrent leur `Database`, et que le registre n'est construit qu'à la demande puis fermé ensuite.

Les tâches sont dans `worker/tasks.py`. Celery ne fournit pas de types, donc mypy le traite comme `Any` (une seule surcharge dans `pyproject.toml`), et les tâches sont enregistrées avec la forme d'appel `shared_task(name=...)(fn)`, parce que mypy en mode strict refuse un décorateur non typé. Il y a trois tâches :

| Tâche | Arguments | Rôle |
| - | - | - |
| `agentops.reap_abandoned_executions` | aucun | Lance la tâche de nettoyage des exécutions abandonnées et renvoie le nombre d'exécutions passées en échec. |
| `agentops.run_workflow` | `tenant_id`, `execution_id` (chaînes) | Appelle `run_execution` via le pont avec `llm=True`, donc chaque lancement a son propre registre de fournisseurs (voir [Lancements](#lancements)). |
| `agentops.reap_runtime` | aucun | Une tâche liée (bound) qui lance la tâche de nettoyage du runtime et renvoie `[resent, failed]`. Elle envoie ses messages par son propre `task.app`, donc le worker ne construit pas de second producteur. |

Le planning beat est dans `worker/schedule.py` :

| Entrée | Tâche | Fréquence | Options |
| - | - | - | - |
| `reap-abandoned-executions` | `agentops.reap_abandoned_executions` | 60 s | `expires` 50 s, pour qu'un worker arrêté ne retrouve jamais un arriéré à son retour |
| `reap-runtime-executions` | `agentops.reap_runtime` | 60 s | `expires` 50 s, pour la même raison |

L'API envoie les messages de lancement avec son propre producteur, dans `modules/runtime/queue.py`. `build_producer` construit une app Celery minimale avec l'URL du broker, le sérialiseur JSON, `accept_content` `["json"]`, sans backend de résultats et avec `task_ignore_result`. `get_producer` la construit au premier lancement et la garde dans `app.state.run_producer`, et le lifespan la ferme à l'arrêt avec `close_producer`. Celery n'est importé qu'à ce premier lancement, et l'API n'importe jamais `worker/` : `create_celery`, le receiver de logs et le filtre `hide_task_data` restent dans le worker. `enqueue` envoie `agentops.run_workflow` par son nom avec `send_task` dans un thread (`asyncio.to_thread`), pour que la publication ne bloque pas la boucle d'événements.

La tâche de nettoyage des exécutions abandonnées (`modules/executions/reaper.py`) :
- Elle liste les tenants actifs (`deleted_at IS NULL`) via le rôle auth, puis traite chaque tenant avec une session `agentops_app` scopée au tenant par lot, avec le `lock_timeout` de 5 s et la relance sur deadlock qu'utilise l'ingestion.
- Un lot sélectionne jusqu'à 500 ids d'exécutions sdk en RUNNING dont le `last_event_at` est plus ancien que maintenant moins `AGENTOPS_SDK_STALE_TIMEOUT_MIN`, les plus anciennes d'abord, avec `FOR UPDATE SKIP LOCKED`. Une ligne tenue par l'ingestion ou par une clôture est laissée pour le passage suivant, et la tâche ne l'attend jamais.
- Un seul `UPDATE ... WHERE id = ANY(:ids)` reprend les conditions de tenant, d'origine, de statut et de seuil comme garde, et fixe `status = 'FAILED'`, `error_type = 'abandoned'`, `ended_at = last_event_at` et `duration_ms` de `started_at` à `last_event_at`, borné entre 0 et 2^31 - 1 comme pour une clôture.
- Les lots se répètent jusqu'à ce que l'un d'eux renvoie moins de 500 lignes, avec au plus 20 tours par tenant et par passage. Au plafond, elle journalise `reaper_round_cap_hit`, et le reste attend la minute suivante.
- Un tenant en erreur journalise `reaper_tenant_failed` avec son id et la seule classe de l'erreur, puis le passage continue avec le tenant suivant. Les tours déjà committés restent comptés. `executions_abandoned` (id du tenant et nombre) n'est journalisé que si le nombre dépasse 0. La tâche n'écrit aucune ligne d'audit, puisqu'il s'agit d'une action système sur un nombre de lignes potentiellement élevé.
- Une clôture tardive d'une exécution nettoyée suit les règles terminales ci-dessous : FAILED une seconde fois ne fait rien, et COMPLETED reçoit un 409 `already_terminal`.

La tâche de nettoyage du runtime (`modules/runtime/reaper.py`) a la même forme : les tenants actifs via le rôle auth, des lots de 500 ids au plus par session scopée au tenant avec le `lock_timeout` de 5 s, la relance sur deadlock et `FOR UPDATE SKIP LOCKED`, au plus 20 tours par tenant et par passage, et `reaper_tenant_failed` (id du tenant et classe de l'erreur) quand un tenant échoue. Pour chaque tenant, elle lance deux lots, dans cet ordre :
- Le lot d'échec prend les exécutions runtime en RUNNING au delà de `started_at + deadline_s + 60 s` (`DEADLINE_GRACE_S`), et les exécutions runtime encore en PENDING plus d'une heure après `created_at` (`PENDING_MAX_AGE`). Un `UPDATE` conditionnel reprend ces conditions et fixe `status = 'FAILED'`, `ended_at` à maintenant, `duration_ms` et `error_type` : `deadline_exceeded` pour une ligne RUNNING, `not_started` pour une ligne PENDING, dont le `started_at` reste null. La tâche n'a pas le chiffreur du tenant, donc elle n'écrit pas de `error_message_enc`. Elle journalise `runtime_deadlines_exceeded` avec le nombre.
- Le lot de renvoi prend les exécutions runtime encore en PENDING, créées il y a plus de 5 min (`PENDING_AFTER`) et dont le `last_event_at` a lui aussi plus de 5 min. Sur une ligne PENDING, `last_event_at` contient l'heure de la dernière mise en file. Le lot le passe à maintenant avec un `UPDATE` conditionnel, committe, puis renvoie `agentops.run_workflow` pour chaque ligne marquée. Comme le marquage précède l'envoi, une panne du broker ne peut pas se transformer en avalanche de messages : une ligne reçoit au plus un message toutes les 5 minutes. Elle journalise `runtime_executions_resent` avec le nombre.
- Le lot d'échec passe en premier, donc une ligne au delà de `PENDING_MAX_AGE` échoue sans recevoir un dernier message. Une ligne PENDING reçoit ainsi environ 12 messages au plus avant d'échouer en `not_started`, et sa place dans le quota de concurrence se libère.
- Les messages de lancement (`agentops.run_workflow`) n'ont pas d'`expires`, contrairement aux entrées du planning beat. Si l'arriéré de la file durait plus longtemps que l'expiration, chaque message expirerait avant qu'un worker ne l'atteigne, et les lancements ne démarreraient jamais.

Configuration (les deux paramètres sont côté serveur) :

| Variable | Défaut | Signification |
| - | - | - |
| `AGENTOPS_CELERY_BROKER_URL` | non défini | URL du broker Redis, `redis://` ou `rediss://` uniquement. Obligatoire pour le worker et beat. L'API n'en a besoin que pour `POST /workflows/{id}/runs`, qui répond 503 `runtime_unavailable` sans elle. Une valeur refusée n'est jamais reprise dans l'erreur. |
| `AGENTOPS_SDK_STALE_TIMEOUT_MIN` | `30` | Minutes après le dernier événement au bout desquelles la tâche de nettoyage fait passer une exécution sdk RUNNING en échec, de 1 à 1440. |

Pour les démarrer, depuis `backend/`, avec le même environnement que l'API plus l'URL du broker :

```
uv run celery -A agentops_server.worker.app worker
uv run celery -A agentops_server.worker.app beat -s /path/to/writable/celerybeat-schedule
```

Le worker utilise le pool prefork par défaut de Celery, et sa bannière affiche le broker avec le mot de passe masqué. Lancez un seul processus beat : avec deux, chaque tâche partirait deux fois. Sans `-s`, beat écrit `celerybeat-schedule` dans son répertoire de travail, donc un système de fichiers racine en lecture seule demande `-s` avec un chemin accessible en écriture. Le dépôt ignore `celerybeat-schedule*`.

## 3. Modèle d'exécution et de traçage

- Une exécution correspond à une trace. Le client fournit le `trace_id` (32 caractères hexadécimaux en minuscules, format W3C trace-context) et le serveur génère l'`id` de l'exécution. La clé d'idempotence est `(tenant_id, trace_id)`.
- Chaque opération enregistrée est un span (`span_id`, 16 caractères hexadécimaux, unique dans son exécution) avec un `parent_span_id` facultatif, un `kind`, des horodatages de début et de fin et un statut. Les événements ponctuels, comme une décision ou un avis de nouvelle tentative, sont des spans dont la fin est égale au début.
- Les types de span sont `llm_call`, `tool_call`, `agent_decision`, `retry`, `error` et `custom`. L'exécution elle-même est la racine de l'arbre de trace : les spans sans parent, ou dont le parent est inconnu, s'y rattachent. Il n'existe pas de span de type `execution`, donc une trace n'a jamais zéro ni deux racines.
- La paire `tool_call` / `tool_result` du SDK donne un seul span : l'appel l'ouvre et le résultat le ferme.
- Les IDs et les noms d'attributs suivent OpenTelemetry (IDs W3C, conventions sémantiques GenAI comme `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`). Un export OTLP pourra ainsi être ajouté plus tard sans migration de données (extension).

### Machine à états d'une exécution

```
PENDING ──▶ RUNNING ──▶ COMPLETED
   │           ├──────▶ FAILED      (erreur, timeout, tentatives épuisées, abandon)
   │           └──────▶ CANCELLED
   ├────────────────────▶ FAILED      (not_started)
   └────────────────────▶ CANCELLED
```

| Origine | De → Vers | Acteur |
| - | - | - |
| sdk | (création) → RUNNING | élément de création de `POST /executions` ou `/ingest` ; `started_at` fourni par le client, sinon l'heure du serveur |
| sdk | RUNNING → COMPLETED / FAILED | clôture (`/complete` ou un élément de clôture de `/ingest`) |
| sdk | RUNNING → CANCELLED | `POST /executions/{id}/cancel`, par un membre (les clés d'API sont refusées) |
| sdk | RUNNING → FAILED (`error_type = abandoned`) | tâche de nettoyage (reaper), toutes les 60 s : `last_event_at` plus ancien que `AGENTOPS_SDK_STALE_TIMEOUT_MIN` (30 par défaut) |
| runtime | (création) → PENDING | `POST /workflows/{id}/runs`, après la vérification des quotas |
| runtime | PENDING → RUNNING | worker, `UPDATE ... WHERE status = 'PENDING' RETURNING id`, qui exige aussi un tenant actif (sort si 0 ligne, donc une tâche relivrée ne s'exécute jamais deux fois) |
| runtime | RUNNING → COMPLETED / FAILED | worker, avec `UPDATE ... WHERE status = 'RUNNING'` ; FAILED avec `error_type = deadline_exceeded` venant de `asyncio.timeout`, ou de la tâche de nettoyage du runtime une fois `started_at + deadline_s + 60 s` dépassé |
| runtime | PENDING / RUNNING → CANCELLED | `POST /executions/{id}/cancel` ; le runner relit le statut avant chaque étape, chaque branche et chaque nouvelle tentative, et s'arrête |
| runtime | PENDING → remise en file | tâche de nettoyage du runtime, pour les exécutions encore en PENDING dont la dernière mise en file date de plus de 5 min (mise en file perdue) |
| runtime | PENDING → FAILED (`error_type = not_started`) | tâche de nettoyage du runtime, pour les exécutions encore en PENDING une heure après leur création |

Les lignes sdk sont implémentées : les lignes de l'API en Phase 2 étape 9, et la tâche de nettoyage en Phase 3 étape 4 (voir [Worker](#worker)). Les lignes runtime et la tâche de nettoyage du runtime sont arrivées avec le runner, en Phase 3 étape 5b.

Les états terminaux sont définitifs. Chaque transition vers un état terminal est un `UPDATE ... WHERE status IN ('PENDING', 'RUNNING')` conditionnel, ou plus étroit : le démarrage runtime utilise `WHERE status = 'PENDING'`, et chaque écriture terminale du runner utilise `WHERE status = 'RUNNING'`, donc une annulation ou une tâche de nettoyage arrivée en premier l'emporte toujours. Rejouer la même transition terminale ne fait rien (idempotence) : une clôture avec le même statut, ou l'annulation d'une exécution déjà CANCELLED. Un autre statut terminal renvoie un 409 `already_terminal`. Les spans qui arrivent après la fin d'une exécution sont stockés, puisqu'ils ont bien eu lieu, et mettent à jour ses totaux, mais ne modifient jamais son statut.

### Sémantique de l'ingestion

Le contrat complet se trouve dans [api-contract.md](api-contract.md#ingestion). En résumé :
- `/ingest` traite les éléments dans l'ordre, chacun dans son propre savepoint, et renvoie un résultat par élément. Les erreurs au niveau de la requête sont réservées aux problèmes d'authentification, de taille, de schéma de l'enveloppe, de limitation de débit et d'attente de verrou.
- Le SDK répète l'élément idempotent de création d'exécution dans chaque lot qui contient des spans ou la clôture de cette exécution. La perte d'un lot précédent ne laisse donc jamais de spans orphelins.
- Le SDK envoie depuis un thread d'arrière-plan par client, dans l'ordre de la file, avec au plus 100 éléments et 900_000 octets par requête. Il ne met la clé d'API que dans l'en-tête `Authorization`, ne suit aucune redirection et vérifie les certificats TLS. Il réessaie les erreurs réseau, les 429 et les 5xx avec backoff, coupe un lot en deux sur un 413, et arrête d'envoyer après un 401 ou un 403 (voir [sdk-design.md § Transport](sdk-design.md#transport)).
- Les upserts de spans fusionnent les moitiés début et fin selon des règles fixes par colonne : les champs de début ne sont jamais écrasés et les champs de fin sont seulement complétés. Les nouvelles tentatives, les rejeux et une fin reçue avant le début sont donc tous sans risque.
- Chaque écriture de span ou de clôture verrouille la ligne de l'exécution (`SELECT ... FOR NO KEY UPDATE`) : les écrivains d'une même exécution passent l'un après l'autre, et chacun recalcule les totaux sur les spans validés.
- Les totaux de l'exécution (tokens, coût) sont recalculés à partir de ses spans `llm_call`, dans la même transaction que chaque lot de spans et chaque clôture. Ils ne sont jamais incrémentés.
- Un lot qui enregistre un nouvel agent prend le verrou de création d'agents du tenant avant tout verrou sur une ligne d'exécution, dans le même ordre que `POST /executions`. Deux lots peuvent quand même rencontrer des traces et des lignes dans un ordre différent. Postgres interrompt alors l'un des deux (deadlock, SQLSTATE 40P01), et le serveur relance toute cette transaction, jusqu'à 3 tentatives ; un troisième deadlock renvoie un 500.
- Une écriture attend un verrou 5 s au plus (`lock_timeout`, sous le `statement_timeout` de 10 s du rôle app), puis répond 503 avec `Retry-After: 1`, et le SDK réessaie.
- Le masquage s'applique aux valeurs complètes, avant la troncature et avant le chiffrement. Les noms, les types d'erreur et les clés d'objet restent en clair : un secret trouvé dans l'un d'eux fait rejeter l'élément au lieu d'être masqué.

### Moteur d'exécution (runtime) côté serveur

Le moteur d'exécution n'exécute que des workflows déclaratifs. L'étape 5a de la Phase 3 livre les définitions : la table `workflows`, le schéma v1 dans `modules/runtime/definition.py` et les routes qui créent et lisent les versions (voir [api-contract.md](api-contract.md#moteur-dexécution-runtime)). L'étape 5b a ajouté les lancements : la route de lancement, le runner dans `modules/runtime/runner.py`, les quotas et la tâche de nettoyage du runtime ([Worker](#worker)).

Pydantic valide une définition une seule fois, à la création de sa version, et cette version est ensuite immuable :

```json
{
  "deadline_s": 120,
  "input_schema": {
    "type": "object",
    "properties": { "query": { "type": "string" } },
    "required": ["query"]
  },
  "steps": [
    { "id": "plan", "type": "llm", "provider": "mock", "model": "mock-small",
      "prompt_template": "Plan research for: $query", "timeout_s": 30,
      "retry": { "max_attempts": 3, "backoff_s": 1.0, "on": ["rate_limited", "timeout", "provider_error"] } },
    { "id": "search", "type": "tool", "tool": "mock_search", "args": { "query": "$query" }, "timeout_s": 10 },
    { "id": "check", "type": "branch",
      "if": { "path": "steps.search.output.count", "equals": 0 }, "then": "fallback", "else": "summarize" },
    { "id": "fallback", "type": "tool", "tool": "template", "args": { "text": "No result for $query" } },
    { "id": "summarize", "type": "llm", "provider": "mock", "model": "mock-small",
      "prompt_template": "Summarize: ${steps.search.output}" }
  ]
}
```

- Le niveau supérieur contient `deadline_s` (1 à 600, 120 par défaut), `input_schema` et `steps` (1 à 50). Chaque objet refuse les champs inconnus, les types sont stricts, et NaN et Infinity sont refusés.
- `input_schema` est un sous-ensemble plat de JSON Schema. `type` vaut `object`, `properties` associe au plus 32 noms à un `type` parmi `string`, `integer`, `number` et `boolean`, et `required` liste des noms déclarés, sans doublon. Les noms respectent `^[a-z][a-z0-9_]{0,31}$`, et `input` et `steps` sont réservés. Les objets imbriqués et les tableaux ne sont pas acceptés.
- Les ids d'étape suivent le même motif, sont uniques et ne peuvent pas valoir `input` ni `steps`. Une étape a l'un de ces trois types :
  - `llm` : `provider`, `model` (1 à 128 caractères imprimables), `prompt_template` (1 à 16384 caractères, retours à la ligne et tabulations admis), un `system_template` facultatif (16384 au plus), `max_tokens` (1 à 32768, 1024 par défaut), une `temperature` facultative (0 à 2), `timeout_s` (1 à 300, 30 par défaut) et `retry`.
  - `tool` : `tool` (`mock_search` ou `template`), `args` avec exactement les noms que prend cet outil (`query` pour `mock_search`, `text` pour `template`), chacun de 4096 caractères au plus, `timeout_s` (1 à 60, 10 par défaut) et `retry`.
  - `branch` : `if` (un `path`, et un `equals` qui est une chaîne de 4096 caractères au plus, un entier, un booléen ou null), `then` et `else`.
- `retry` a `max_attempts` (1 à 5, 1 par défaut), `backoff_s` (0 à 30, 1.0 par défaut) et `on`, un sous-ensemble sans doublon de `rate_limited`, `timeout` et `provider_error` (les trois par défaut).
- `prompt_template`, `system_template` et les arguments d'outil utilisent `string.Template` avec des noms pointés. Il n'y a ni langage d'expressions ni `eval`. `$query` ou `${input.query}` lit une propriété de l'entrée, `${steps.plan.output}` lit ce qu'une étape précédente a renvoyé, et `$$` écrit un `$` littéral. Chaque segment de chemin après le premier commence par une lettre ou un chiffre, donc un chemin ne peut pas désigner un attribut dunder. Les entrées sont des scalaires : un chemin sous l'une d'elles, comme `$query.first`, est refusé.
- Les références sont résolues à la création. Un template ou un chemin de branche qui désigne une entrée inconnue, ou une étape qui ne vient pas plus tôt dans la liste, reçoit un 422. Un chemin d'étape doit continuer par `output` (`steps.<id>.output`, puis des clés ou des index de liste), donc `${steps.search}` et `${steps.search.count}` reçoivent aussi un 422. Le `then` et le `else` d'une branche doivent désigner des étapes placées après elle. Les branches ne sautent qu'en avant, donc chaque lancement se termine.
- `provider` doit figurer dans les `allowed_providers` du tenant. Le fournisseur compatible OpenAI passe par l'entrée `openai`, quel que soit son nom système, comme dans `resolve`. La création ne vérifie pas que le serveur détient une clé pour ce fournisseur.
- Les outils intégrés de la v1 sont `mock_search` (fixtures déterministes) et `template`. `calculator` et `json_extract` ont été retirés de la v1 sur décision de l'utilisateur le 2026-12-19. Aucun outil n'accède au réseau.
- Aucun champ n'accepte d'URL ni d'identifiants, puisque les champs inconnus sont refusés. Une URL écrite dans un prompt est acceptée. Les secrets sont refusés : chaque chaîne et chaque clé de la définition, ainsi que les clés du JSON contenu dans une chaîne, passent par le moteur de masquage avec les paramètres du tenant, et toute détection renvoie un 422 `definition_secret`.
- La définition brute fait au plus 65536 octets de JSON UTF-8, mesurés avec l'espacement jsonb avant l'analyse. La forme stockée est mesurée de nouveau dans Postgres en texte jsonb, parce que jsonb écrit certains nombres en entier et que les valeurs par défaut ajoutent des champs. Un CHECK sur la table impose la même limite.
- La forme stockée est la définition normalisée : valeurs par défaut remplies, avec `if` et `else` sous leurs noms JSON.

#### Lancements

`POST /workflows/{id}/runs` ([api-contract.md](api-contract.md#moteur-dexécution-runtime)) démarre un lancement dans `service.start_run` :
- Sans `AGENTOPS_CELERY_BROKER_URL`, il répond 503 `runtime_unavailable` avant de lire quoi que ce soit.
- `check_input` vérifie l'entrée par rapport à `input_schema` : types stricts, tous les noms obligatoires présents, aucun nom inconnu, et des chaînes de 16384 caractères au plus (`MAX_INPUT_STRING`). Les messages nomment le chemin, jamais la valeur, et une propriété inconnue est signalée par `input: unknown property`, puisque son nom est un texte du client.
- L'entrée est masquée avec les paramètres du tenant. Une entrée que le masquage tronquerait (plus de 256 KiB en JSON) reçoit un 422 au lieu d'être stockée coupée, car les étapes verraient alors une entrée modifiée. Le résultat est chiffré dans `executions.input_enc`.
- Sous un verrou consultatif par tenant (`runs:{tenant_id}`, tenu jusqu'au commit), le service lit les quotas et la consommation du jour, puis insère l'exécution : `origin = runtime`, PENDING, le `name` du workflow, `metadata` `{"workflow_version": n}`, un `trace_id` aléatoire, et `last_event_at` fixé à l'heure de création, qui sert aussi d'heure de première mise en file.
- Après le commit, il met en file `agentops.run_workflow` avec seulement l'id du tenant et l'id de l'exécution, et un `time_limit` de `deadline_s + 30`. Si l'envoi échoue, la route répond quand même 202 et journalise `runtime_enqueue_failed`. La ligne est committée, donc la tâche de nettoyage du runtime la renvoie au bout de 5 minutes.

`run_execution`, dans `modules/runtime/runner.py`, exécute le lancement. Toutes ses dépendances lui sont passées (base de données, paramètres, registre de fournisseurs, sleep, horloge), donc les tests le pilotent sans Celery. Aucune transaction ne reste ouverte pendant un appel de fournisseur ou d'outil. Il renvoie le statut terminal qu'il a écrit, ou None s'il n'en a écrit aucun.
- Il commence par réclamer la ligne, de PENDING à RUNNING, avec `started_at` et `last_event_at`, à condition que le tenant soit actif (`deleted_at IS NULL`). Si aucune ligne ne change, il rend la main tout de suite sans rien écrire : le message a été relivré, le lancement était déjà démarré, annulé ou nettoyé, ou le tenant a été supprimé.
- Il charge ensuite la définition, déchiffre l'entrée et charge le chiffreur et les paramètres de masquage du tenant.
- Les étapes s'exécutent dans l'ordre de la liste. Une branche saute en avant jusqu'à sa cible, et les étapes qu'elle saute ne s'exécutent jamais.
- Avant chaque tentative d'étape et chaque branche, il relit le statut, avec la même condition de tenant actif. Tout autre statut que RUNNING (annulé, nettoyé, tenant supprimé) arrête le lancement, et plus rien n'est écrit. Avant une tentative llm, la même lecture charge les `allowed_providers` du tenant et vérifie les quotas journaliers.

Chemins dans les templates et les branches :
- `$query` et `${input.query}` lisent une entrée. `${steps.<id>.output}` lit la sortie d'une étape, puis des clés d'objets et des index de listes. Rien n'utilise `getattr`.
- Une référence à une étape qui ne s'est pas exécutée (une branche l'a sautée), une clé ou un index absent, ou une entrée facultative absente dans un template font échouer le lancement avec `invalid_reference`. Le message d'erreur est `invalid reference: <path>`, avec le seul chemin tiré de la définition.
- Dans le `if.path` d'une branche, une entrée ou une clé absente se lit comme null. Une étape qui ne s'est pas exécutée donne quand même `invalid_reference`.
- Une valeur de type chaîne entre telle quelle dans un template. Toute autre valeur y entre en JSON compact.
- Un template rendu fait au plus 65536 caractères (`MAX_RENDERED_CHARS`, soit quatre entrées à leur limite). La taille est calculée avant de construire le texte, et un résultat plus grand fait échouer le lancement avec `template_too_large`. La sortie d'une étape peut être reprise dans les templates suivants : sans ce plafond, la taille se multiplierait à chaque étape.

Les branches comparent avec l'égalité JSON : `true` n'est pas `1`, `1` est égal à `1.0`, et les autres valeurs doivent avoir le même type et la même valeur. Chaque branche écrit un span `agent_decision` dont les attributs contiennent `agentops.branch_target` et `agentops.branch_matched`.

Sorties : une étape `llm` renvoie le texte de la réponse. `mock_search` renvoie `{"count": n, "results": [...]}` : des résultats fixes pour quelques requêtes connues, aucun pour `""`, `nothing` et `no results` (pour pouvoir tester une branche sur un compte de 0), et sinon une liste dérivée d'un hash de la requête, qui ne la reprend jamais. `template` renvoie son `text` rendu. La sortie de l'exécution est celle de la dernière étape exécutée, masquée puis chiffrée dans `output_enc`.

Spans :
- Chaque tentative écrit un span, `llm_call` ou `tool_call`, avec son numéro `attempt` à partir de 1, le statut `ok` ou `error`, et le type d'erreur dans `error_type`. L'entrée rendue (`system` et `prompt`, ou les arguments de l'outil) et la sortie sont masquées avec les paramètres du tenant, puis chiffrées.
- Un span `llm_call` porte `provider`, `model` et les nombres de tokens, et son coût vient de `model_prices` comme à l'ingestion. Une tentative en échec ne déclare aucune consommation, donc elle est facturée à zéro token.
- Entre deux tentatives, un span `retry` porte le numéro de la tentative suivante et les attributs `agentops.error_type` et `agentops.delay_s`.
- Chaque écriture de span recalcule les totaux de l'exécution à partir de ses spans, dans la même transaction, comme l'ingestion.
- Quand une annulation arrive pendant un appel en cours, le span de cet appel est quand même écrit et les totaux recalculés, car le coût a été dépensé et les quotas doivent le compter. Le statut n'est jamais écrasé.

Timeouts, nouvelles tentatives et échéance :
- Une tentative `llm` tourne sous `asyncio.timeout(timeout_s)`, et `LLMRequest.timeout_s` donne la même limite au fournisseur. Une tentative `tool` tourne sous `asyncio.timeout(timeout_s)`. Quand l'un des deux expire, le type d'erreur est `timeout`.
- Une tentative en échec est relancée si son type figure dans `retry.on` et qu'il reste des tentatives. `invalid_request` n'est jamais dans `on`, donc il termine toujours le lancement. Après la dernière tentative, le lancement échoue avec le dernier type : `rate_limited`, `timeout`, `provider_error` ou `invalid_request`.
- Le délai vaut `backoff_s * 2**(attempt - 1) * uniform(0.5, 1)`, et au moins `retry_after_s` pour `rate_limited`. Un délai qui atteindrait l'échéance globale fait échouer le lancement tout de suite avec `deadline_exceeded`. Le statut est relu avant le span `retry` et l'attente, donc une annulation arrivée pendant la tentative n'a ni l'un ni l'autre.
- `asyncio.timeout(deadline_s)` couvre tout le lancement après la réclamation, et le fait échouer avec `deadline_exceeded`. Une `TimeoutError` que cette échéance n'a pas levée se termine en `internal_error`. Le `time_limit` de Celery (`deadline_s + 30`) ne sert que de filet de sécurité, et la tâche de nettoyage du runtime fait échouer une ligne RUNNING `deadline_s + 60` s après son démarrage.

Chaque écriture terminale est un `UPDATE ... WHERE status = 'RUNNING'` qui fixe `ended_at` et `duration_ms`, donc une annulation ou une tâche de nettoyage l'emporte toujours. COMPLETED stocke la sortie. FAILED stocke `error_type` et un message chiffré, qui est le texte fixe `Workflow run failed: <error_type>`, ou le chemin de la référence pour `invalid_reference`, jamais un texte du fournisseur. Toute autre exception fait échouer le lancement avec `internal_error`, et la ligne de log `runtime_run_failed` ne porte que l'id de l'exécution et la classe de l'erreur. Si même cette écriture échoue, `runtime_finish_failed` est journalisé et la tâche de nettoyage du runtime fait échouer la ligne après son échéance.

#### Quotas

Les quotas protègent les clés de fournisseurs du serveur lui-même, donc seules les exécutions runtime comptent. Ils sont stockés dans `tenants.quotas`, que seul un owner modifie (`PATCH /tenant`), et une clé absente ou null prend sa valeur par défaut :

| Clé | Défaut | Refus avec (`detail`) |
| - | - | - |
| `max_concurrent_runs` | 5 | `concurrent_runs` |
| `max_tokens_per_day` | 1000000 | `tokens_per_day` |
| `max_cost_usd_per_day` | 10 | `cost_usd_per_day` |

- La consommation (`quotas.usage`) tient en une requête : le nombre d'exécutions runtime ouvertes (PENDING ou RUNNING), et les tokens et le coût des exécutions runtime ouvertes ou terminées depuis 00:00 UTC aujourd'hui, chacune comptée en entier. Un lancement qui passe minuit compte en entier le jour où il se termine : aucune dépense n'échappe à la fenêtre, au prix d'un double comptage de ce qu'il a dépensé avant minuit.
- `POST /workflows/{id}/runs` vérifie les trois sous le verrou par tenant, et un quota est épuisé dès que la consommation atteint la limite (`>=`). La réponse est un 429 `quota_exceeded` avec le nom du quota dans `detail`.
- Le runner vérifie de nouveau les deux quotas journaliers au démarrage et avant chaque tentative llm, et fait échouer le lancement avec `quota_exceeded`. La concurrence n'est vérifiée que pour un nouveau lancement.
- `DELETE /executions/{id}` répond 409 `counted_in_quota` pour une exécution runtime ouverte ou terminée depuis 00:00 UTC, la même fenêtre, pour qu'un admin ne puisse pas faire baisser la dépense qu'un owner a plafonnée.
- La branche des exécutions terminées utilise l'index partiel `executions_runtime_ended` (migration 0008), et celle des exécutions ouvertes `executions_open_last_event`.

#### Types d'erreur

Une exécution runtime FAILED a l'une de ces valeurs d'`error_type` :

| `error_type` | Écrit par | Quand |
| - | - | - |
| `quota_exceeded` | runner | Un quota journalier est épuisé au démarrage ou avant une tentative llm. |
| `provider_not_allowed` | runner | Le fournisseur de l'étape ne figure plus dans `allowed_providers` au moment de la tentative. |
| `provider_not_configured` | runner | Le fournisseur est autorisé, mais le serveur ne détient pas de clé pour lui. |
| `invalid_reference` | runner | Un chemin désigne une étape qui ne s'est pas exécutée, une clé ou un index absent, ou une entrée facultative absente dans un template. |
| `template_too_large` | runner | Un template rendu dépasserait 65536 caractères. |
| `rate_limited`, `timeout`, `provider_error`, `invalid_request` | runner | Le type de la dernière tentative, quand il ne reste plus de nouvelle tentative. |
| `deadline_exceeded` | runner, tâche de nettoyage du runtime | L'échéance globale a expiré, ou un délai avant nouvelle tentative la dépasserait ; ou la ligne est encore RUNNING `deadline_s + 60` s après son démarrage. |
| `internal_error` | runner | Toute autre exception. |
| `not_started` | tâche de nettoyage du runtime | La ligne est encore PENDING une heure après sa création. |

## 4. Suivi des LLM et des coûts

### Fournisseurs LLM

`modules/llm` place chaque fournisseur derrière un même protocole (étape 3 de la Phase 3). Le runner l'appelle depuis l'étape 5b, et l'évaluateur `llm_judge` le fera en Phase 5.

- Le protocole `LLMProvider` a un `name` en lecture seule, la valeur canonique de `gen_ai.system`, et `async complete(request: LLMRequest) -> LLMResponse`.
- `LLMRequest` : `model` (1 à 128 caractères imprimables), un prompt `system` facultatif, `messages` (1 à 100, de rôle `user` ou `assistant`), `max_tokens` (1 à 32768, 1024 par défaut), une `temperature` facultative (0 à 2) et `timeout_s` (1 à 300, 30 par défaut). Les prompts doivent pouvoir s'encoder en UTF-8 : un surrogate isolé est donc refusé avant qu'un fournisseur ne s'exécute.
- `LLMResponse` : `provider`, `model` (1 à 128 caractères imprimables), `text`, `input_tokens` et `output_tokens` (entiers stricts de 0 à 100000000), `latency_ms` (0 à 2^31 - 1) et `finish_reason` (64 caractères imprimables au plus, ou null).
- Les trois modèles sont figés et refusent les champs inconnus. Les prompts et le texte de la réponse n'apparaissent pas dans leurs reprs, donc une requête journalisée ne les contient jamais.

Les erreurs portent un `kind`, que lit la politique de relance du moteur d'exécution (la liste `on` d'une étape), et un message générique fixe :

| Kind | Erreur | Levée pour |
| - | - | - |
| `rate_limited` | `RateLimited` | HTTP 429. `retry_after_s` vient de `Retry-After`, en secondes ou sous forme de date HTTP, plafonné à 300 s, et vaut null quand l'en-tête manque ou est illisible. |
| `timeout` | `Timeout` | HTTP 408 et 504, un timeout httpx, ou l'échéance totale de la requête (`timeout_s`). |
| `invalid_request` | `InvalidRequest` | HTTP 400, 404, 413 et 422, et un modèle mock inconnu. |
| `provider_error` | `ProviderError` | Tout autre statut hors 2xx (401, 403, 3xx puisque les redirections ne sont pas suivies, 5xx, 529), une erreur de transport, un corps de plus de 4 MiB, un corps de succès compressé, une réponse qui échoue à la validation, et un appel sur un client fermé. |

Le `code` d'une erreur garde le `error.type` (ou le `error.code`) du fournisseur seulement s'il compte 1 à 64 lettres minuscules ou underscores, si bien qu'aucune clé ni aucune URL n'y tient. Sinon il vaut null.

Implémentations :
- `MockProvider(seed)` ne fait aucune I/O et ne dort jamais. Il connaît `mock-small` et `mock-large`, et tout autre modèle reçoit `InvalidRequest`. Le texte, les nombres de tokens et une latence entre 20 et 499 ms viennent d'un SHA-256 de la graine et de la requête : la même requête donne donc toujours la même réponse. Un marqueur dans un prompt lève l'erreur correspondante : `[mock:rate_limited]` (avec `retry_after_s` à null, pour que les tests n'attendent jamais), `[mock:timeout]`, `[mock:provider_error]` et `[mock:invalid_request]`. Le modèle est vérifié avant les marqueurs. La sortie s'arrête à `max_tokens`, avec `finish_reason` à `length` quand elle est coupée et à `stop` sinon.
- `OpenAICompatibleProvider` envoie un POST à `{base_url}/chat/completions` avec `Authorization: Bearer`. Le prompt système passe en premier, sous forme de message `system`. Son `name` est `AGENTOPS_OPENAI_COMPAT_SYSTEM`. Le corps porte `max_tokens`, et la v1 le garde. Les modèles OpenAI récents attendent `max_completion_tokens` ; si l'un d'eux refuse la requête avec un 400, le lancement échoue avec `invalid_request`, qui n'est jamais relancé.
- `AnthropicProvider` envoie un POST à `{base_url}/v1/messages` avec `x-api-key` et `anthropic-version: 2023-06-01`. Le prompt système est le champ `system` de premier niveau, le texte réunit les blocs `text`, et `finish_reason` reprend `stop_reason`.
- Chacun des deux fournisseurs HTTP a son propre client httpx, sans redirections, sans proxy venu de l'environnement, avec vérification TLS et un plafond de 4 MiB sur le corps. [security-model.md](security-model.md#fournisseurs-llm) liste ces contrôles.

Configuration (côté serveur uniquement ; un fournisseur est configuré quand sa clé est définie) :

| Variable | Défaut | Rôle |
| - | - | - |
| `AGENTOPS_OPENAI_COMPAT_BASE_URL` | `https://api.openai.com/v1` | URL de base de l'endpoint compatible OpenAI. |
| `AGENTOPS_OPENAI_COMPAT_API_KEY` | non définie | Sa clé : ASCII imprimable sans espace. |
| `AGENTOPS_OPENAI_COMPAT_SYSTEM` | `openai` | Son nom dans le registre et son `gen_ai.system`. Doit correspondre à `^[a-z0-9][a-z0-9._-]{0,63}$` ; `mock` et `anthropic` sont refusés, pour qu'il ne puisse pas remplacer un autre fournisseur. |
| `AGENTOPS_ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | URL de base de l'API Anthropic. |
| `AGENTOPS_ANTHROPIC_API_KEY` | non définie | Sa clé : ASCII imprimable sans espace. |
| `AGENTOPS_LLM_MOCK_SEED` | `42` | Graine de `MockProvider`. |

Registre et résolution :
- Au démarrage, le lifespan de l'application appelle `build_registry(settings)` et range le résultat dans `app.state.llm_providers`. Le registre contient toujours `mock`, contient le fournisseur compatible OpenAI sous son nom de système quand sa clé est définie, et contient `anthropic` quand cette clé-là est définie. À l'arrêt, `close_registry` ferme les clients HTTP avant Redis et la base. Chaque démarrage construit des clients neufs, car un client httpx fermé ne peut pas être rouvert.
- `resolve(registry, tenant_allowed_providers, name)` vérifie d'abord la liste d'autorisation du tenant, pour qu'un tenant ne puisse pas sonder les clés que détient le serveur. Une étape peut désigner le fournisseur compatible OpenAI par son nom de système (par exemple `groq`) ou par `openai`, et les deux passent par l'entrée `openai` de la liste d'autorisation. Tout autre nom est vérifié tel quel. Un nom absent de la liste reçoit un 422 `provider_not_allowed`. Un nom personnalisé inconnu comme `azure` ne peut jamais être autorisé, et reçoit donc ce code lui aussi.
- Un nom autorisé sans fournisseur configuré reçoit un 422 `provider_not_configured`. Ces deux erreurs sont des erreurs de validation et non des `LLMError`, donc la politique de relance ne les voit jamais. Pendant un lancement, le runner résout le fournisseur avant chaque tentative llm avec une liste d'autorisation relue, et chacune de ces erreurs fait échouer le lancement avec le même nom comme `error_type`.

Tenants et vocabulaire :
- Les URL de base et les identifiants viennent uniquement de la configuration du serveur (environnement / coffre de secrets). Les tenants désignent les fournisseurs par leur nom. `tenants.allowed_providers` vaut `{mock}` par défaut, et l'activation d'un fournisseur externe est une action owner auditée. Son vocabulaire (`mock`, `openai`, `anthropic`) reste une constante du code.
- Vocabulaire des fournisseurs : il existe une seule valeur canonique, égale à `gen_ai.system` (`openai`, `anthropic`, `mock`, le nom de système configuré pour le fournisseur compatible OpenAI, ou le texte libre déclaré par un utilisateur du SDK). Les agents, les spans et les tarifs l'utilisent tous.

### Coût
- Le coût est calculé côté serveur à l'ingestion, à partir de la table versionnée `model_prices`, avec le prix en vigueur à la date du span (sa fin, sinon son début, en UTC). La recherche essaie d'abord une correspondance exacte `(provider, model)`. Sinon, une ligne de prix dont le modèle est un préfixe du modèle du span ne s'applique que si le reste du nom est un suffixe de date ou d'alias : `-20240806`, `-2024-08-06`, `-latest`, ou la même chose après `@`. Tout le reste est un modèle inconnu.
- La conception disait d'abord « le plus long préfixe l'emporte ». Une simple règle de préfixe valoriserait `gpt-4o-mini` au tarif de `gpt-4o`, ou un nouveau `claude-opus-5-6` au tarif de `claude-opus-5`, alors que ce sont des modèles différents, à des prix différents. Avec le suffixe obligatoire, un nom donné ne peut correspondre qu'à un seul préfixe au plus, donc la règle du plus long préfixe ne change jamais le résultat.
- Un prix calculé l'emporte toujours, et le `usage.cost_usd` du client est alors ignoré. Le coût du client n'est gardé que si aucun prix ne s'applique (`cost_source = client_reported`) ; sinon `cost_source = unknown_model` et `cost_usd = NULL`. Les tarifs sont des données de seed accompagnées d'une date `effective_from` et d'une note de source, jamais des constantes dans le code, et l'interface présente tous les coûts comme *estimés*. Les règles complètes sont dans [database-schema.md](database-schema.md#sémantique-des-coûts).

## 5. Analytique

Les agrégations sont des requêtes SQL sur `executions` et `spans`, passant par la session scopée au tenant, dans `modules/analytics`. Chaque requête nomme aussi le tenant dans ses conditions et ses jointures, si bien que RLS reste une deuxième couche. Les cinq routes sont en lecture seule, pour les viewers et les clés `read` ; les champs sont décrits dans [api-contract.md](api-contract.md#monitoring-llm-et-analytics). Définitions :
- Taux de succès = COMPLETED / (COMPLETED + FAILED), calculé sur les seules exécutions terminées, et null s'il n'y en a aucune. Les alertes `failure_rate` utilisent le même dénominateur. La latence des exécutions (moyenne, percentiles, histogramme) compte les mêmes exécutions COMPLETED et FAILED, donc le p95 d'overview et celui de latency concordent.
- Au niveau des exécutions, un filtre par fournisseur ou modèle signifie « a au moins un span `llm_call` avec ce fournisseur ou ce modèle » (sous-requête `EXISTS`). La liste des exécutions et l'analytique partagent ce filtre et les filtres de périmètre (tenant, agent, statut, origine, fenêtre). Les métriques LLM (tokens, latence par appel, coût par fournisseur et par modèle, taux d'erreur) filtrent directement les spans. Sur la route costs, un filtre par fournisseur ou modèle fait aussi porter le total et le coût par agent sur les seuls spans correspondants, ce qui écarte les dépenses d'un autre fournisseur dans la même exécution.
- Les métriques au niveau des spans atteignent les spans à travers leur exécution : la fenêtre et les filtres d'exécution s'appliquent donc au `created_at` de l'exécution parente.
- Le filtre d'origine exclut `demo` par défaut, sauf dans un tenant de démo, où il vaut `demo` par défaut.
- Les totaux de coût sont accompagnés de `unknown_cost_executions`, et les lignes par modèle de `unknown_cost_calls`, pour qu'un prix inconnu n'apparaisse jamais comme 0 $. Seuls les spans `llm_call` portent un coût.
- Les séries temporelles utilisent des intervalles `date_trunc` en UTC naïf, complétés par des zéros grâce à `generate_series` : l'heure jusqu'à 2 jours, le jour jusqu'à 90 jours, la semaine (qui commence le lundi) au delà, et 2000 intervalles au plus. Les percentiles utilisent `percentile_cont`.

Garde-fous sur la base partagée :
- Le rôle app a un `statement_timeout` de 10 s et un `idle_in_transaction_session_timeout` de 30 s. Une requête d'analytique tourne dans une seule transaction de tenant, qui commence par abaisser `statement_timeout` à 3 s avec `set_config(..., true)`, la forme fonction de `SET LOCAL`. Une instruction annulée (SQLSTATE 57014) répond 503 `analytics_timeout` avec `Retry-After: 5`, et les autres erreurs de base ne sont pas traduites.
- Concurrence par tenant : un script Lua incrémente `ao:analytics:<tenant_id>` dans Redis et refuse une cinquième requête en cours avec un 429 `analytics_busy` et `Retry-After: 1`. Une requête refusée décrémente tout de suite sans toucher à l'expiration de 60 s ; une requête acceptée la rafraîchit et décrémente quand elle se termine. La prise et la libération du slot vont jusqu'au bout même quand la requête est annulée. Quand Redis est en panne, la requête passe sans être comptée et un avertissement est journalisé.
- Plafond par processus : un `asyncio.Semaphore` de 8 qui n'attend jamais, vérifié avant le slot du tenant, refuse avec le même 429. Chaque requête d'analytique occupe une connexion du pool, et le pool par défaut de SQLAlchemy en donne 15 par processus (5 + 10 en débordement) : deux tenants qui occupent leurs 4 slots laissent donc encore 7 connexions à l'ingestion et au CRUD.
- Les fenêtres sont vérifiées avant toute prise de slot : 366 jours au plus sur overview et timeseries, 90 jours au plus sur les routes au niveau des spans tant que les rollups n'existent pas, et rien avant le 2000-01-01.
- Index : aucune migration n'a été nécessaire. Sous le rôle app, EXPLAIN a montré les requêtes sur les exécutions sur `executions_tenant_created`, `executions_tenant_agent_created` ou `executions_tenant_status_created`, les requêtes sur les spans sur `spans_tenant_llm_model_started` ou `spans_tenant_execution_started`, et les jointures sur les agents sur `agents_tenant_id_id`. Une fenêtre qui couvre une grande part de la table passe par un parcours séquentiel, comme prévu.

## 6. Évaluations

- Les évaluateurs déterministes sont des fonctions pures dans `domain/evaluators` : `exact_match`, `contains`, `regex_match` (module Python `re` sur des motifs définis côté serveur et de longueur limitée, exécutés avec une limite de taille), `json_schema` (validation de sortie structurée), `execution_success`, `latency_threshold` (score de 1 jusqu'à la cible, puis décroissance linéaire jusqu'à 0 à `max_ms`) et `tool_usage` (outils requis ou interdits, ordre facultatif, nombre maximal d'appels).
- Les valeurs attendues viennent de `params.expected` (une constante) ou de `params.expected_from: "metadata.<key>"`, qui lit, pour chaque exécution, les métadonnées posées par le SDK. Une même suite peut donc noter des exécutions aux entrées différentes.
- L'évaluateur par modèle est `llm_judge`, avec une grille de critères. Il passe par l'abstraction des fournisseurs, sur des payloads masqués, et seulement si le tenant autorise ce fournisseur. Le contenu jugé est placé dans des sections de données délimitées, et la documentation comme l'interface indiquent que le contenu évalué peut influencer le juge (injection de prompt). Les résultats sont stockés avec `kind = model_based`, le fournisseur et le modèle du juge et la version du prompt. Ils s'affichent avec un badge distinct et la mise en garde qu'il s'agit de l'avis d'un modèle et non d'une mesure objective. Un juge qui tourne sur `MockProvider` est étiqueté « juge mock ».
- Une suite est une liste de critères. Une exécution d'évaluation applique une suite à un ensemble d'exécutions et enregistre un `criteria_snapshot` : modifier la suite plus tard ne change pas le sens des anciens résultats. Les résumés de run donnent séparément la moyenne pondérée déterministe et la moyenne pondérée par modèle, plus un taux de réussite, sans jamais les combiner. Une comparaison est soit le diff de deux runs, soit un critère suivi dans le temps (`/evaluations/trends`).
- Une suite qui a déjà des runs est archivée au lieu d'être supprimée.

## 7. Alertes

Une règle comporte une métrique (`failure_rate`, `avg_latency_ms`, `p95_latency_ms`, `cost_usd`, `consecutive_failures`), un comparateur, un seuil, une fenêtre, un périmètre d'agent facultatif, `min_executions` et un délai de carence. Celery beat évalue les règles actives chaque minute : il liste les tenants via le rôle auth, puis évalue les règles de chaque tenant dans une transaction scopée à ce tenant. La logique d'évaluation est une fonction pure appliquée à des métriques agrégées. Les transitions sont conditionnelles (`UPDATE alert_rules SET state = 'triggered' WHERE id = ? AND state = 'ok' RETURNING id`), et la ligne `alert_events` n'est insérée dans la même transaction que si une ligne est renvoyée ; deux évaluations qui se chevauchent ne déclenchent donc jamais deux fois. En v1, les notifications restent dans l'application : la page d'historique des alertes et un badge de non-lus. `notification_status` enregistre l'état de livraison, ce qui permettra d'ajouter des canaux webhook (extension) sans changer le schéma.

## 8. Choix techniques et compromis

| # | Décision | Alternatives | Raisons / coût |
| - | - | - | - |
| T1 | Monolithe modulaire + un worker | Microservices | Un seul code, pas de logique dupliquée, stack locale simple. Coût : on passe à l'échelle par processus, pas par module. |
| T2 | Celery + Redis ; chaque tâche exécute sa coroutine avec `asyncio.run`, crée son propre engine NullPool et ses clients de fournisseurs dans la coroutine et les libère dans `finally` | arq (en maintenance), Dramatiq, Taskiq | Celery est l'option demandée, éprouvée, et inclut beat. Coût : un pont sync/async, confiné à `worker/` et couvert par un test qui lance deux tâches à la suite dans un même processus. Les tâches ne reçoivent que des IDs, `task_ignore_result=True`, sérialiseur JSON, arguments masqués dans les logs. |
| T3 | PostgreSQL pour les traces et l'analytique | ClickHouse / TimescaleDB | Un seul stockage, des transactions, la RLS. Coût : l'analytique ralentit à très fort volume de spans. Plus tard : partitionnement mensuel de `spans` sur le `created_at` de l'exécution parente (copié sur le span et inclus dans la clé unique), et rollups. |
| T4 | Payloads (entrées, sorties, messages d'erreur, stack traces) chiffrés au repos avec des clés par tenant | JSONB en clair | On considère les traces comme confidentielles. Coût : pas de recherche SQL dans les payloads ; les métadonnées et attributs masqués restent interrogeables. |
| T5 | Row-Level Security de Postgres en plus des filtres par tenant dans les services | Filtres dans les services uniquement | Défense en profondeur contre un `WHERE tenant_id` oublié. Coût : un `set_config` par transaction et trois rôles de base. La RLS ne protège pas contre l'injection SQL (du SQL injecté peut appeler `set_config`) ; ce sont les requêtes paramétrées qui le font. |
| T6 | Écriture synchrone à l'ingestion (upsert par lot) | File d'abord, écriture ensuite | Plus simple, et l'interface relit immédiatement ce qui vient d'être écrit. À revoir avec une file si le p95 de latence d'ingestion dépasse 250 ms. |
| T7 | `trace_id`/`span_id` fournis par le client, IDs de ligne générés par le serveur, upserts idempotents | Tout attribué par le serveur | Le SDK peut réessayer sans risque et n'attend jamais d'aller-retour ; les IDs côté serveur évitent les collisions de clés primaires entre tenants. |
| T8 | `uv` pour l'environnement Python avec un lockfile épinglé par hash, npm pour le frontend | pip-tools, poetry, pnpm | Rapide et reproductible. `uv` doit être installé en local (il ne l'est pas encore). |
| T9 | Jeton d'accès JWT (15 min, sans claim de rôle) + jeton de rafraîchissement opaque à rotation dans un cookie httpOnly | Sessions serveur uniquement | Authentification sans état sur le chemin critique. Le rôle est lu en base à chaque requête (avec cache), et la révocation passe par les familles de refresh et `token_version`. |

## 9. Risques techniques

| Risque | Impact | Mesure d'atténuation |
| - | - | - |
| Périmètre très large | Modules inachevés présentés comme terminés | Jalons par phase, liste des extensions, test automatisé du parcours final, README qui ne liste que les fonctionnalités validées. |
| Faux négatifs du masquage | Secrets persistés | Détection en plusieurs couches, chiffrement au repos, masquage côté SDK, tests sur corpus (y compris des secrets coupés à la limite de troncature). Risque résiduel documenté. |
| Mauvaise configuration de la RLS | Isolation contournée sans que personne ne le voie | Rôle app non propriétaire, `FORCE ROW LEVEL SECURITY`, prédicats `NULLIF(current_setting(..., true), '')`. Tests : sans tenant fixé, zéro ligne ; deux commits dans un même appel de service restent scopés ; tentatives inter-tenants sur chaque ressource. |
| SQLAlchemy async dans Celery | Bugs de boucle d'événements ou de pool | Engine et clients par tâche, test de deux tâches à la suite. |
| Dérive des données de tarifs | Estimations de coût fausses | Tarifs versionnés, correspondance par préfixe, mention « estimé », modèles inconnus signalés. |
| Pertes d'événements dans le SDK | Traces incomplètes | File bornée, résultats par élément, élément de création répété dans chaque lot, nouvelles tentatives avec backoff, `flush()`, `shutdown()` et un flush `atexit`, compteurs d'événements perdus ; documenté comme « au mieux ». Un lot en cours de nouvelle tentative retient les lots derrière lui : une longue panne remplit donc la file, et les nouveaux éléments sont abandonnés. Les exécutions abandonnées apparaissent en FAILED. |
| Un tenant surcharge les ressources partagées | Service dégradé pour tous | Limitation de débit, limites de concurrence sur l'analytique, timeouts de requêtes, quotas du moteur d'exécution. |
| Données de démo mélangées aux données réelles | Métriques trompeuses | `origin` fixée par le serveur, démo réservée aux tenants `is_demo`, filtres par défaut, bandeau. |
