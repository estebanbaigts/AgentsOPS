# Conception du SDK Python (`agentops`)

Le SDK vit dans son propre package dans `sdk/`, avec son propre `pyproject.toml` et aucune dépendance au code serveur. Sa seule dépendance d'exécution est `httpx>=0.27,<1`. Il supporte Python ≥ 3.10, car les agents des clients ne tournent pas tous sur 3.12.

Statut : la phase 4 construit le SDK en trois étapes. L'étape 1, le cœur, est faite : configuration, traces, spans, `llm_call`, `log_event`, sérialisation, masquage côté client et file en mémoire. L'étape 2 ajoute le transport qui envoie la file vers `POST /api/v1/ingest`. L'étape 3 lance les tests d'intégration contre le vrai backend et ferme la revue de la phase 4. Tant que l'étape 2 n'est pas là, le SDK construit chaque élément et le met en file, mais n'envoie rien. Les sections ci-dessous indiquent ce qui est construit et ce qui arrive à l'étape 2.

Le SDK est en Python pur, par décision de l'utilisateur du 2026-12-20. Un SDK Rust ne servirait qu'aux agents écrits en Rust, ou ferait office de cœur partagé derrière des bindings PyO3. Presque tous les agents IA tournent en Python (LangChain, les SDK d'OpenAI et d'Anthropic, CrewAI), et le SDK ne fait que mettre des événements en file et les envoyer par HTTP : un cœur Rust coûterait donc bien plus de travail pour un gain de vitesse que personne ne remarquerait.

## Objectifs et non-objectifs

- Un développeur instrumente un agent en quelques lignes, et le SDK ne fait jamais planter l'application hôte ni ne la ralentit de façon perceptible.
- Le SDK n'instrumente pas automatiquement n'importe quel agent. Il enregistre ce que le développeur encapsule, et le tableau ci-dessous fait office de contrat.

| Enregistré automatiquement dès que vous utilisez `client.trace(...)` | Nécessite une instrumentation explicite |
| - | - |
| Début et fin de l'exécution, durée totale | Appels LLM : prompt, réponse, provider, modèle, tokens (`trace.llm_call(...)` ou un span) |
| Statut final : COMPLETED ; FAILED en cas d'exception ; FAILED avec le type d'erreur `Cancelled` après `trace.cancel()` | Appels d'outils, avec leurs arguments et leurs résultats |
| Type, message et stack trace des exceptions levées dans le bloc `with` | Décisions de l'agent, nouvelles tentatives |
| Timing des spans, imbrication et liens parent/enfant pour chaque `trace.span(...)` | Entrée et sortie de l'exécution (argument `input=`, `trace.set_output(...)`) |
| Exceptions levées dans un span (span marqué `error`) | Métadonnées et attributs personnalisés |

Les clôtures de `/ingest` n'acceptent que COMPLETED et FAILED, et `POST /executions/{id}/cancel` est réservé aux members : `trace.cancel()` ne peut donc pas produire CANCELLED. Il termine la trace en FAILED avec l'erreur `{"type": "Cancelled", "message": "trace.cancel() was called"}`. Une exception levée dans le même bloc l'emporte sur l'annulation.

Si le processus meurt avant la fermeture de la trace, le serveur passe l'exécution en FAILED (`abandoned`) une fois le délai d'inactivité écoulé.

## API publique

```python
from agentops import AgentOps

client = AgentOps(
    api_key=os.environ["AGENTOPS_API_KEY"],   # lu depuis AGENTOPS_API_KEY si absent
    endpoint="http://localhost:8000",          # http en clair autorisé seulement pour les hôtes loopback
    verify=True,               # vérification TLS : bool, ou chemin vers un bundle CA (par ex. la CA racine locale de Caddy)
    batch_size=100,            # nombre max d'éléments par requête
    max_batch_bytes=900_000,   # flush aussi avant la limite de 1 MiB du serveur
    flush_interval=2.0,        # secondes
    max_queue_size=10_000,     # borné ; les nouveaux éléments sont abandonnés (et comptés) quand la file est pleine
    request_timeout=5.0,
    max_retries=5,             # backoff exponentiel + full jitter, respecte Retry-After
    redact=True,               # masquage côté client avant que les données quittent le processus
    enabled=True,              # False -> client no-op (tests, dev local)
    allow_insecure=False,      # requis pour envoyer vers un endpoint http:// hors loopback
)

with client.trace(agent_name="research-agent", name="nightly", input={"q": "..."},
                  metadata={"environment": "development"}) as trace:
    with trace.span("plan", kind="agent_decision") as span:
        span.set_output({"next": "search"})

    with trace.span("web_search", kind="tool_call", input={"query": "..."}) as span:
        span.set_output({"results": []})

    trace.llm_call(name="summarize", provider="anthropic", model="...",
                   input=messages, output=text, input_tokens=812, output_tokens=240,
                   latency_ms=1310)          # envoyé comme un seul span phase="complete"

    trace.log_event(event_type="tool_call", name="web_search", input={...})    # exemple du README
    trace.log_event(event_type="tool_result", name="web_search", output={...}) # ferme le tool_call ouvert
    trace.set_output({"answer": "..."})

# code async : même API
async with client.trace(agent_name="research-agent") as trace:
    async with trace.span("fetch", kind="tool_call"):
        ...

client.flush(timeout=5)   # aussi enregistré via atexit
client.shutdown()
client.stats()            # {"sent": ..., "dropped": ..., "rejected": ..., "retried": ...}
```

Les signatures telles que construites à l'étape 1 :

| Objet | Membres |
| - | - |
| `AgentOps(api_key=None, *, ...)` | Les options ci-dessus. Tout ce qui suit `api_key` est keyword only. Attributs `enabled` et `endpoint`. |
| `client.trace(agent_name=None, name=None, input=None, metadata=None, agent_id=None)` | Renvoie une `Trace`. Il faut exactement un des deux, `agent_name` ou `agent_id`. |
| `client.flush(timeout=None)`, `client.shutdown()` | Ne font rien jusqu'à l'étape 2. |
| `client.stats()` | `{"sent": 0, "dropped": n, "rejected": 0, "retried": 0}` jusqu'à l'étape 2 : seul `dropped` compte. |
| `Trace` | `with` ou `async with` ; `trace_id`, `set_output(value)`, `cancel()`, `span(...)`, `llm_call(...)`, `log_event(...)`. |
| `trace.span(name, kind="custom", input=None, attributes=None, attempt=1)` | Renvoie un `Span`. |
| `trace.llm_call(name, provider, model, *, input, output, input_tokens, output_tokens, latency_ms, cost_usd, status="ok", error, attributes)` | Tout ce qui suit `model` est keyword only et vaut `None` par défaut. `error` prend une exception ou une chaîne. |
| `trace.log_event(event_type, name, input=None, output=None, attributes=None)` | Voir les règles d'appariement ci-dessous. |
| `Span` | `with` ou `async with` ; `span_id`, `parent_span_id`, `set_output(value)`, `set_attribute(key, value)`, `set_attributes(dict)`, `set_usage(input_tokens, output_tokens, cost_usd=None)`. |
| `agentops.__version__` | `"0.1.0"` |

`trace_id` et `span_id` sont générés à la création de l'objet, donc `trace.trace_id` se lit avant le bloc `with`. Les objets factices ont `""`.

`log_event` suit ces règles, pour que l'exemple de la spécification ait un comportement prévisible :
- `llm_call` et `tool_call` ouvrent un span nommé `name`. Un `llm_response` ou un `tool_result` ultérieur avec le même `name` ferme l'appel ouvert le plus récent du kind apparié, avec sa sortie et ses attributs.
- Tout autre événement, ou un résultat sans appel ouvert correspondant, est enregistré comme un événement ponctuel : kind `llm_call` ou `tool_call` pour un résultat sans appel, le type d'événement lui-même quand c'est un kind de span du serveur, `custom` sinon. Les événements ponctuels portent l'attribut `log_event.type`, donc un événement personnalisé garde son type.
- Les spans encore ouverts à la fermeture de la trace sont fermés avec le statut `unset`.

### Validation et cas no-op

Le constructeur ne lève `ValueError` que pour une valeur d'option invalide (mauvais type ou hors limites), avant qu'aucune trace n'existe :

| Option | Valeurs acceptées |
| - | - |
| `batch_size` | entier de 1 à 500 |
| `max_batch_bytes` | entier de 1024 à 1,000,000 |
| `flush_interval`, `request_timeout` | nombre fini de secondes supérieur à 0 |
| `max_queue_size` | entier d'au moins 1 |
| `max_retries` | entier de 0 à 10 |
| `verify` | bool, ou chemin vers un bundle CA sous forme de chaîne |

Tout le reste passe en no-op au lieu de lever une exception. Le client est désactivé et renvoie des traces factices qui acceptent tous les appels et n'enregistrent rien, dans ces cas :
- `enabled=False`, qui ne journalise rien.
- La clé d'API, passée en argument ou lue dans `AGENTOPS_API_KEY`, manque ou ne correspond pas à `aok_<8 lettres minuscules ou chiffres>_<64 caractères hexadécimaux>` : un WARNING, qui ne montre jamais la valeur.
- Le garde-fou refuse l'endpoint (voir Sécurité du transport) : une ERROR.

`client.trace()` renvoie une trace factice avec un WARNING quand il ne reçoit ni `agent_name` ni `agent_id`, ou les deux, un `agent_name` qui n'est pas une chaîne imprimable de 1 à 100 caractères, ou un `agent_id` qui ne se lit pas comme un UUID. `span()`, `llm_call()` et `log_event()` appelés hors d'une trace ouverte sont ignorés avec un WARNING. Un span ouvert une deuxième fois est ignoré avec un WARNING, et la sortie correspondante ne fait rien.

Les valeurs que le serveur refuserait sont corrigées ou retirées. Chaque correction journalise un WARNING par client et par type de problème, sauf le nettoyage de `error.type` et le plafond de `latency_ms`, qui ne journalisent rien :
- Les noms des traces, des spans, de `llm_call` et de `log_event` perdent leurs caractères non imprimables (contrôles C0 et C1, séparateurs de ligne et de paragraphe, contrôles bidi, surrogates isolés), sont masqués quand `redact=True` (le serveur refuse un secret dans un nom), puis nettoyés de leurs espaces de bord et coupés à 100 caractères. Un résultat vide devient `"unnamed"`, et un nom de trace vide est retiré.
- `error.type` perd les mêmes caractères, sans masquage, puis est nettoyé de ses espaces de bord et coupé à 128 caractères, avec `"Error"` en repli.
- Les nombres de tokens qui ne sont pas des entiers ou sortent de 0 à 1e8 sont retirés.
- `cost_usd` est arrondi à 6 décimales, et retiré hors de 0 à 1e6.
- Un kind de span inconnu devient `custom`, et un `attempt` hors de 1 à 32767 devient 1.
- Un statut `llm_call` inconnu devient `unset`.
- `latency_ms` est plafonné à 7 jours. Une valeur non finie ou qui n'est pas supérieure à 0 compte pour 0.
- Des `metadata` qui ne sont pas un dict sont retirées.

### Forme des éléments

Chaque opération met en file des éléments `/ingest`. Les clés dont la valeur est `None` sont omises. Les horodatages sont en UTC avec les millisecondes et un `Z`, comme `2026-12-20T10:15:01.433Z`.

| Élément | Champs |
| - | - |
| execution (entrée dans la trace) | `type`, `trace_id`, `agent_name` ou `agent_id`, `name`, `started_at`, `input`, `metadata` |
| début de span (entrée dans le span) | `type: "span"`, `trace_id`, `span_id`, `parent_span_id`, `kind`, `name`, `phase: "start"`, `attempt`, `input`, `start_time` |
| fin de span (sortie du span) | les mêmes champs d'identité, `phase: "end"`, `attempt`, `attributes`, `output`, `usage`, `end_time`, `status` (`ok`, `error` ou `unset`), `error: {type, message, stack}` |
| point (`log_event`, span d'erreur de la trace) | champs d'identité, `phase: "point"`, `input`, `attributes`, `output`, `start_time`, `status`, `error` |
| complete (`llm_call`) | champs d'identité, `phase: "complete"`, `input`, `attributes` (avec `gen_ai.system` et `gen_ai.request.model`), `output`, `usage: {input_tokens, output_tokens, cost_usd}`, `start_time` (maintenant moins `latency_ms`), `end_time`, `status`, `error` |
| completion (sortie de la trace) | `type`, `trace_id`, `status` (`COMPLETED` ou `FAILED`), `ended_at`, `output`, `error: {type, message}` |

Les attributs ne vont que sur l'élément qui termine un span, jamais sur l'élément de début. Le serveur fusionne les attributs en gardant les clés déjà stockées, donc une valeur modifiée avec `set_attribute` après le début serait perdue sinon. Un span de longue durée n'affiche donc aucun attribut avant sa fin.

Les clôtures n'ont pas de champ pour la stack. Quand une exception sort du bloc de la trace, la stack va sur un span ponctuel de kind `error`, nommé d'après le type de l'exception, avec le statut `error`. Ce span est omis quand un span a déjà enregistré le même objet exception.

Un `GeneratorExit`, que reçoit un générateur quand son consommateur s'arrête plus tôt, est une fin normale : le span se termine en `ok` et la trace en COMPLETED.

## Fonctionnement interne

- Propagation du contexte (construit) : une variable `contextvars` porte le span courant, donc l'imbrication fonctionne entre tâches asyncio et entre threads lancés avec `contextvars.copy_context()`. Un span fermé dans un autre contexte ne touche pas au span courant. Quand des spans se ferment dans le désordre, le contexte revient à l'ancêtre ouvert le plus proche.
- Identifiants (construit) : `trace_id` (32 caractères hexadécimaux) et `span_id` (16 caractères hexadécimaux) viennent de `secrets.token_hex`. Le serveur s'appuie sur eux pour l'idempotence et génère ses propres ID de ligne.
- File (construit) : le code utilisateur se contente de mettre en file, avec un `put_nowait` non bloquant dans une `queue.Queue` bornée. Une file pleine abandonne le nouvel élément, le compte dans `stats()["dropped"]` et journalise un WARNING. `client._drain()` renvoie les éléments en file pour les tests, jusqu'à ce que le transport les consomme.
- Transport (étape 2) : chaque client lance un thread daemon en arrière-plan, propriétaire de la file et d'un `httpx.Client` (`trust_env` laissé à la valeur par défaut de httpx, `follow_redirects=False`). Le code sync et le code async partagent ce transport, donc aucune boucle d'événements n'est nécessaire. Les lots partent vers `POST /api/v1/ingest`. Tout lot qui contient des spans ou la clôture d'une trace contient aussi l'élément `execution` idempotent de cette trace.
- Traitement des réponses (étape 2), en mode dégradé :

| Réponse | Comportement |
| - | - |
| 200 avec des éléments `rejected` | Abandonner seulement les éléments rejetés, les compter dans `stats()["rejected"]`, journaliser un WARNING par code (jamais le payload). Jamais réessayé. |
| Erreur réseau, 5xx, 429 | Réessayer le lot avec backoff (`Retry-After` respecté), puis l'abandonner et le compter. |
| 413 | Couper le lot en deux et réessayer. Un élément seul encore trop gros est abandonné. |
| 422 (enveloppe) | Abandonner le lot et journaliser un WARNING avec le `title` du problème. |
| 401 / 403 | Désactiver l'envoi pour toute la durée de vie du client et journaliser une ERROR (clé invalide ou révoquée). |
| File pleine | Abandonner le nouvel élément et le compter. |

  Les erreurs du SDK ne remontent jamais dans le code utilisateur : une panne interne journalise un WARNING par type, jamais le payload, et l'opération est sautée. Les exceptions levées par le code utilisateur dans les blocs `with`, `BaseException` comprise, sont enregistrées puis relancées telles quelles, avec leur traceback d'origine.
- Sérialisation (construit) : `prepare()` transforme n'importe quelle valeur en données JSON et ne lève jamais d'exception. Les chaînes, les booléens et `None` passent tels quels. Les flottants gardent leur valeur, avec `"NaN"`, `"Infinity"` et `"-Infinity"` pour les autres ; un entier de plus de 14000 bits devient `[agentops:unrepresentable]`. Les dates et heures passent par `isoformat()`, et `UUID`, `Decimal` et les chemins deviennent des chaînes. Les bytes deviennent `[agentops:bytes len=N]`. Les mappings deviennent des dicts à clés chaînes, et les listes, tuples et sets deviennent des listes. Les NamedTuples, les dataclasses, `SimpleNamespace` et les objets qui ont `model_dump()` deviennent des dicts, pour que le masquage par clé voie leurs champs. Tout autre objet devient son `repr`, coupé à 1000 caractères ; avec `redact=True`, le masquage passe avant la coupe. Un cycle donne `[agentops:cycle]`, la profondeur 32 donne `[agentops:max_depth]`, et au delà de 200000 nœuds les conteneurs s'arrêtent sur `[agentops:max_nodes]`. Un nœud dont la conversion échoue devient son repr, donc une valeur hostile ne perd que son propre champ.
- Masquage et taille (construit) : avec `redact=True`, le masquage s'exécute sur les données JSON, puis la taille est mesurée. Au delà de 256 KiB, la valeur est remplacée par `{"agentops.truncated": true, "preview": <les 4096 premiers caractères du JSON masqué>}`. Les métadonnées et les attributs sont mesurés tels que jsonb les écrit (séparateurs `", "` et `": "`, flottants en virgule fixe), comme le serveur les mesure. Les surrogates isolés sont remplacés par U+FFFD partout, et NUL aussi dans les métadonnées et les attributs. Les messages d'erreur et les stack traces doivent rester des chaînes : ils sont donc masqués, puis coupés à 256 KiB.
- Règles de masquage (construit) : le jeu de règles par défaut du serveur, embarqué dans `agentops/redaction.py` sans aucun import du serveur : la liste de blocage des clés avec ses suffixes bénins et ses clés de tokens protégées, les détecteurs d'identifiants, le JSON contenu dans des chaînes masqué récursivement, une profondeur de 32 et une limite d'analyse de 1 MiB par chaîne. Le serveur masque de nouveau de toute façon, car il ne fait pas confiance au client. La copie embarquée diffère volontairement sur quatre points :
  - configuration par défaut uniquement : pas de détection des emails ni des numéros de téléphone, pas de clés propres au tenant, et aucun compteur renvoyé ;
  - le détecteur de cartes utilise un motif glouton, parce que les quantificateurs possessifs du serveur demandent Python 3.11 ; il trouve les mêmes suites et ne revient jamais en arrière ;
  - une clé de dict qui contient un secret devient le marqueur de masquage, suivi de ` #n` pour garder des clés uniques, parce que le serveur refuse un secret dans une clé ;
  - les chaînes de moins de 13 caractères, la longueur de la plus courte correspondance, sautent les détecteurs, et un préfiltre peu coûteux passe avant eux.

  `backend/tests/sdk_contract/test_redaction_parity.py` garde les deux copies alignées : il compare les tables de règles et les constantes, et fait passer les propres cas de masquage du serveur dans le SDK.
- Sécurité du transport (construit) : le garde-fou refuse un endpoint qui n'est pas une chaîne, contient un espace ou un caractère de contrôle, ne se parse pas, n'est pas en `http` ou `https` avec un hôte, contient des identifiants (`user:pass@`), ou porte une query ou un fragment. Le `http://` en clair est refusé sauf si l'hôte est exactement `localhost`, `127.0.0.1` ou `::1` (sans tenir compte de la casse), ou si `allow_insecure=True` est défini, auquel cas il journalise un WARNING. Un slash final est retiré et un préfixe de chemin est accepté. `client.endpoint` n'est défini qu'une fois l'endpoint accepté, donc un endpoint refusé n'apparaît jamais dans `repr`, et un client désactivé affiche `''`. La clé d'API n'apparaît jamais dans `repr`, `str` ni dans les logs.
- Compatibilité avec fork (étape 2) : le transport redémarre à la demande après `os.fork()` (détecté par une vérification du PID), si bien que les workers prefork de gunicorn et de Celery ne partagent jamais un thread mort.

## Plan de tests

- Unitaires (étape 1, 158 tests dans `sdk/tests`, 99 % de couverture de `src/agentops`, verts sur Python 3.10 et 3.15) : construction et bornes des options, la clé d'API et son absence de `repr`, `str` et des logs, le garde-fou sur les endpoints non sécurisés, le mode no-op, le débordement de la file, la forme des éléments, la relance avec la traceback d'origine, l'annulation, l'imbrication du contexte (threads avec `copy_context`, `asyncio.gather`, fermeture dans le désordre, réutilisation d'un span), l'appariement de `log_event`, le nettoyage des noms et des valeurs, la sérialisation de valeurs hostiles, le masquage avant la troncature, et les détecteurs embarqués en temps linéaire sur des entrées de 1 MiB.
- Contrat avec le backend (étape 1, 101 tests dans `backend/tests/sdk_contract`) : chaque élément que construit le SDK est validé par `IngestItem` et accepté par un vrai `POST /api/v1/ingest`, valeurs hostiles comprises, et la relecture par l'API montre les statuts, les types d'erreur, les tokens et l'arbre de spans attendus. Les tests de parité du masquage forment le reste. Ces tests chargent le SDK depuis `../sdk/src` par chemin relatif.
- Tests de transport avec `httpx.MockTransport` (étape 2) : chaque ligne du tableau des réponses, découpage des lots, ordre, calendrier de backoff, et répétition de l'élément d'exécution dans chaque lot.
- Intégration (étape 3, fin de la revue de la phase 4) : le SDK face au vrai backend dans docker compose. Relire via l'API l'arbre de la trace, les tokens, le coût, le statut d'échec et le sort des exécutions abandonnées.
