# Conception du SDK Python (`agentops`)

Le SDK vit dans son propre package dans `sdk/`, avec son propre `pyproject.toml` et aucune dépendance au code serveur. Sa seule dépendance d'exécution est `httpx`. Il supporte Python ≥ 3.10, car les agents des clients ne tournent pas tous sur 3.12.

## Objectifs et non-objectifs

- Un développeur instrumente un agent en quelques lignes, et le SDK ne fait jamais planter l'application hôte ni ne la ralentit de façon perceptible.
- Le SDK n'instrumente pas automatiquement n'importe quel agent. Il enregistre ce que le développeur encapsule, et le tableau ci-dessous fait office de contrat.

| Enregistré automatiquement dès que vous utilisez `client.trace(...)` | Nécessite une instrumentation explicite |
| - | - |
| Début et fin de l'exécution, durée totale | Appels LLM : prompt, réponse, provider, modèle, tokens (`trace.llm_call(...)` ou un span) |
| Statut final : COMPLETED ; FAILED en cas d'exception ; CANCELLED via `trace.cancel()` | Appels d'outils, avec leurs arguments et leurs résultats |
| Type, message et stack trace des exceptions levées dans le bloc `with` | Décisions de l'agent, nouvelles tentatives |
| Timing des spans, imbrication et liens parent/enfant pour chaque `trace.span(...)` | Entrée et sortie de l'exécution (argument `input=`, `trace.set_output(...)`) |
| Exceptions levées dans un span (span marqué `error`) | Métadonnées et attributs personnalisés |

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

`log_event` suit ces règles, pour que l'exemple de la spécification ait un comportement prévisible :
- `llm_call` et `tool_call` ouvrent un span nommé `name`. Un `llm_response` ou un `tool_result` ultérieur avec le même `name` ferme le plus récent span ouvert de ce nom.
- Tout autre événement, ou un résultat sans appel ouvert correspondant, est enregistré comme un événement ponctuel (kind `custom`, ou le kind correspondant).
- Les spans encore ouverts à la fermeture de la trace sont fermés avec le statut `unset`.

## Fonctionnement interne

- Propagation du contexte : des `contextvars` portent la trace et le span courants. L'imbrication fonctionne donc entre tâches asyncio et entre threads lancés avec `contextvars.copy_context()`.
- Identifiants : `trace_id` (32 caractères hexadécimaux) et `span_id` (16 caractères hexadécimaux) viennent de `secrets.token_hex`. Le serveur s'appuie sur eux pour l'idempotence et génère ses propres ID de ligne.
- Transport : chaque client lance un thread daemon en arrière-plan, propriétaire d'une `queue.Queue` bornée et d'un `httpx.Client` (`trust_env` laissé à la valeur par défaut de httpx, `follow_redirects=False`). Le code utilisateur se contente de mettre en file, avec un `put_nowait` non bloquant. Le code sync et le code async partagent ce transport, donc aucune boucle d'événements n'est nécessaire. Les lots partent vers `POST /api/v1/ingest`. Tout lot qui contient des spans ou la complétion d'une trace contient aussi l'élément `execution` idempotent de cette trace.
- Les réponses sont traitées en mode dégradé :

| Réponse | Comportement |
| - | - |
| 200 avec des éléments `rejected` | Abandonner seulement les éléments rejetés, les compter dans `stats()["rejected"]`, journaliser un WARNING par code (jamais le payload). Jamais réessayé. |
| Erreur réseau, 5xx, 429 | Réessayer le lot avec backoff (`Retry-After` respecté), puis l'abandonner et le compter. |
| 413 | Couper le lot en deux et réessayer. Un élément seul encore trop gros est abandonné. |
| 422 (enveloppe) | Abandonner le lot et journaliser un WARNING avec le `title` du problème. |
| 401 / 403 | Désactiver l'envoi pour toute la durée de vie du client et journaliser une ERROR (clé invalide ou révoquée). |
| File pleine | Abandonner le nouvel élément et le compter. |

  Les erreurs du SDK ne remontent jamais dans le code utilisateur. Les exceptions levées par le code utilisateur dans les blocs `with` sont enregistrées puis relancées telles quelles.
- Masquage : avec `redact=True`, le SDK applique la liste de blocage des noms de clés et les détecteurs de formats d'identifiants avant la mise en file. C'est le même jeu de règles que les valeurs par défaut du serveur, embarqué sous forme d'un petit module. Le serveur masque de nouveau de toute façon, car il ne fait pas confiance au client.
- Sérialisation et taille : un encodeur JSON tolérant convertit les objets non sérialisables en `repr` tronqué. Le masquage s'exécute avant la troncature des valeurs de plus de 256 KiB.
- Sécurité du transport : le SDK refuse un endpoint `http://` sauf si l'hôte est `localhost`, `127.0.0.1` ou `::1`, ou si `allow_insecure=True` est défini, auquel cas il journalise un avertissement.
- Compatibilité avec fork : le transport redémarre à la demande après `os.fork()` (détecté par une vérification du PID), si bien que les workers prefork de gunicorn et de Celery ne partagent jamais un thread mort.

## Plan de tests

- Unitaires : imbrication du contexte (sync, threads, `asyncio.gather`), appariement de `log_event`, masquage, sérialisation et ordre de troncature, débordement de la file, calendrier de backoff, mode no-op, garde-fou sur les endpoints non sécurisés.
- Tests de transport avec `httpx.MockTransport` : chaque ligne du tableau des réponses, découpage des lots, ordre, et répétition de l'élément d'exécution dans chaque lot.
- Intégration (gate de la phase 4) : le SDK face au vrai backend dans docker compose. Relire via l'API l'arbre de la trace, les tokens, le coût, le statut d'échec et le sort des exécutions abandonnées.
