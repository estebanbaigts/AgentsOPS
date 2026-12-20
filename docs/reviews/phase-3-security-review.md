# Phase 3 : revue de sécurité

Ce document couvre les jalons de sécurité atteints pendant la Phase 3. La Phase 3 atteint un seul jalon, le jalon 5 (intégrations LLM externes). Il est revu en plusieurs parties, à mesure qu'arrivent les étapes qui apportent les appels LLM : d'abord les intégrations des fournisseurs, puis les étapes qui les appellent.

## Jalon 5, partie 1 : intégrations des fournisseurs

Date : 2026-12-18

### Périmètre

Étape 3 de la Phase 3 : le paquet `modules/llm` (types de requête et de réponse, erreurs, `MockProvider`, le fournisseur compatible OpenAI et le fournisseur Anthropic, le registre et `resolve`), les six paramètres des fournisseurs et leurs validateurs dans `core/config.py`, le cycle de vie du registre dans `main.py`, et le passage de httpx du groupe dev aux dépendances d'exécution. Pas encore commité.

Rien n'appelle encore les fournisseurs. Le moteur d'exécution, ses quotas et l'évaluateur `llm_judge` seront revus dans les prochaines parties du jalon 5.

### Méthode

Trois relecteurs ont travaillé chacun sous un seul angle : secrets, protocole et cycle de vie. Ils ont signalé 11 constats, qui se ramènent à 8 problèmes distincts, puisque trois ont été relevés sous deux angles. Aucun n'est critique. Le correcteur les a tous reproduits, a d'abord écrit un test qui échouait pour chacun (32 cas de test échouaient sur l'ancien code), puis a corrigé les causes.

Le contrôle final a lancé ruff, ruff format check, mypy strict, la vérification du lockfile uv et toute la suite sous couverture, puis des tests de mutation sur une copie de travail hors du dépôt. Chacune des 15 mutations qui annulent un correctif a fait échouer un test, tout comme les mutations des contrôles centraux : les clés dans les logs, le contexte d'exception conservé, le corps brut dans un message, `follow_redirects`, la traduction des statuts, l'échéance, les plafonds de `Retry-After`, les vérifications des URL de base, les vérifications de la liste d'autorisation dans `resolve` et les noms réservés. Trois mutations ont survécu : la suppression du plafond du corps, `trust_env=True` et `verify=False`. Le contrôle a aussi confirmé deux régressions par des sondes exécutées, et a fait échouer l'étape sur un trou majeur dans les tests.

Les correctifs du contrôle final ont fermé ses 5 constats, chacun après l'échec d'un test de non-régression sur l'ancien code (9 échouaient avant les correctifs). Sans les deux vérifications du plafond, les nouveaux tests du plafond échouent, et les mutations de `trust_env` et de `verify` font chacune échouer le nouveau test du client. Le script de mutation complet n'a pas été relancé.

### Constats

| Gravité | Problème | Résultat |
| - | - | - |
| Majeur | Une date `Retry-After` avec une année ou un décalage énorme faisait lever `OverflowError` à `parsedate_to_datetime`, et `complete()` laissait sortir l'exception brute au lieu de `RateLimited`. | Corrigé. Le parseur la traite comme illisible, donc le 429 reste `RateLimited` avec `retry_after_s` à null. |
| Majeur | Un corps d'erreur JSON très imbriqué, bien en dessous du plafond, faisait lever `RecursionError` à `json.loads`, et `complete()` laissait sortir l'exception brute au lieu de `ProviderError`. Deux angles l'ont signalé. | Corrigé. Le lecteur du code d'erreur le traite comme une absence de code, et le statut est traduit comme d'habitude. |
| Majeur | Un surrogate UTF-16 isolé dans un prompt, que le JSON d'un tenant peut transporter, levait une `UnicodeEncodeError` brute pendant que httpx encodait le corps. | Corrigé. `Message.content` et `LLMRequest.system` doivent pouvoir s'encoder en UTF-8, donc la requête est refusée avant qu'un fournisseur ne s'exécute, mock compris. |
| Majeur | Les clients étaient construits dans `create_app` et fermés pour de bon à l'arrêt, donc tout appel après un premier lifespan levait une `RuntimeError` httpx nue. | Corrigé. Le lifespan construit le registre au démarrage et le ferme à l'arrêt, et un appel sur un client fermé lève `ProviderError`. |
| Mineur | Les clés d'API n'étaient pas validées. Un saut de ligne final ou un caractère non ASCII échouait dans httpx pendant la construction des en-têtes, avec la clé sur le chemin de l'erreur. Deux angles l'ont signalé. | Corrigé. Les deux paramètres de clé doivent être en ASCII imprimable sans espace, et le démarrage échoue avec un message qui ne nomme que le champ. |
| Mineur | Le plafond de 4 MiB comptait les octets décompressés après chaque lecture réseau, donc une bombe gzip pouvait se déployer en mémoire avant la vérification. Deux angles l'ont signalé. | Corrigé. Les requêtes envoient `Accept-Encoding: identity`, et un corps compressé est refusé avant d'être lu. |
| Mineur | La vérification des URL de base passait par `urlsplit`, qui ne lit pas les URL comme httpx, donc une valeur comme `https://[v1.x]/` passait le démarrage puis faisait échouer chaque appel avec une `httpx.InvalidURL` brute. | Corrigé. La valeur est aussi lue par `httpx.URL`, et les deux hôtes doivent concorder. |
| Mineur | `LLMResponse` n'avait pas de borne haute sur les nombres de tokens, la latence ou le modèle, et les parseurs acceptaient des nombres envoyés sous forme de chaînes : un endpoint pouvait renvoyer un `prompt_tokens` de 10^15 ou un nom de modèle de 100k caractères. | Corrigé. Les nombres de tokens réutilisent le type strict `Tokens` (0 à 100000000), la latence s'arrête à 2^31 - 1, `model` compte 1 à 128 caractères imprimables, et toute violation devient `ProviderError`. |
| Majeur (contrôle final) | Aucun test ne vérifiait le plafond de 4 MiB. Les corps trop gros ne contenaient que des espaces, qui échouent de toute façon au parsing JSON, donc supprimer les deux vérifications du plafond laissait verts les 217 tests de `tests/llm`. | Corrigé. Les corps commencent par du JSON valide et sont complétés au delà du plafond, l'un avec `Content-Length` et l'autre envoyé en flux sans. |
| Mineur (contrôle final) | Rien ne testait `trust_env=False` ni `verify=True`, car httpx ignore les deux quand un test passe son propre transport. | Corrigé. Un test construit le client par défaut avec `HTTPS_PROXY` défini, et vérifie qu'aucun proxy n'est monté et que TLS exige des certificats. |
| Mineur (contrôle final) | Régression du correctif des URL de base : httpx renvoie l'hôte décodé en IDNA, donc chaque hôte punycode était refusé. | Corrigé. La comparaison utilise l'hôte ASCII de httpx, et une URL punycode figure dans la liste des tests acceptés. |
| Mineur (contrôle final) | Régression du correctif gzip : une réponse d'erreur compressée devenait `ProviderError`, donc un 429 perdait `RateLimited` et son `retry_after_s`, et un 408 ou un 504 perdait `Timeout`. Un en-tête `Content-Encoding` vide était refusé lui aussi. | Corrigé. Un statut d'erreur compressé est traduit à partir de son statut sans lire le corps, un corps de succès compressé est toujours refusé, et un en-tête vide compte comme identity. |
| Mineur (contrôle final) | `finish_reason` n'avait pas de borne, donc un fournisseur pouvait renvoyer plusieurs Mo que le moteur d'exécution stockerait plus tard. | Corrigé. Il compte 64 caractères imprimables au plus, sinon `ProviderError`. `provider` reste sans borne, car c'est toujours le nom de fournisseur du serveur lui-même, jamais une valeur tirée de la réponse. |

### Verdict

Le jalon 5, partie 1 (intégrations des fournisseurs), est validé : aucun constat critique, et aucun constat majeur encore ouvert. Le jalon 5 dans son ensemble reste ouvert jusqu'à la revue du moteur d'exécution et du juge.

Tests à la fin de l'étape : 1244 réussis, 95 % de couverture (100 % sur `modules/llm` et `main.py`, 99 % sur `core/config.py`, dont la seule ligne manquée est `get_settings()`), ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- Chaque test de fournisseur utilise un transport httpx simulé. Les vrais endpoints d'OpenAI et d'Anthropic n'ont pas été appelés.
- Les limites de connexions et le timeout de connexion de 5 s n'ont pas de test.
- Les deux vérifications du plafond se couvrent l'une l'autre : en supprimer une seule passe encore, parce que l'autre refuse le corps.
- Le test du client lit des attributs privés de httpx (`_mounts` et le contexte TLS du pool), donc une mise à jour de httpx peut le casser.
- Les variables locales des frames et le contexte d'une exception httpx peuvent encore contenir les en-têtes de la requête. Un gestionnaire d'erreurs qui les enregistre (une option « include locals » à la Sentry) exposerait la clé du fournisseur. Rien de tel n'est configuré.
- Le fournisseur compatible OpenAI envoie `max_tokens`. Les modèles OpenAI récents attendent `max_completion_tokens`, ce que l'étape du moteur d'exécution doit vérifier.
- Le vocabulaire de `allowed_providers` reste une constante du code, donc le serveur détient au plus un endpoint compatible OpenAI.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalon 5, partie 2 : définitions de workflows (étape 5a)

Date : 2026-12-19

### Périmètre

Étape 5a de la Phase 3 : la migration 0007 (la table `workflows` et `executions_workflow_fkey`), le paquet `modules/runtime` (le schéma de définition v1, le service et les trois routes), l'action d'audit `workflow.created` et le routeur dans `main.py`. Deux petits déplacements l'accompagnent : `MULTILINE_PRINTABLE` vit désormais dans `core/text.py`, et l'utilitaire de clés de l'ingestion est public sous le nom `object_keys` dans `modules/executions/service.py`. Pas encore commité.

Rien n'exécute encore de workflow. Le runner, les quotas et les tâches de nettoyage du runtime arrivent à l'étape 5b, qui ferme le jalon 5.

### Méthode

Trois relecteurs ont travaillé chacun sous un seul angle : définition, tenants et API. Ils ont signalé 7 constats, qui se ramènent à 6 problèmes distincts, puisque les angles tenants et API ont relevé le même. Un seul est majeur et aucun n'est critique. Le correcteur les a tous reproduits, et chaque nouveau test de non-régression échouait sur l'ancien code avant le correctif.

Le contrôle final a lancé ruff, ruff format check, mypy strict, la vérification du lockfile uv, le grep des tirets et toute la suite sous couverture, puis 47 mutations sur une copie de travail hors du dépôt. 42 ont été détectées, dont chaque correctif et les règles centrales : branches uniquement vers l'avant, références, liste des arguments d'outil autorisés, les deux plafonds de taille, refus des secrets sans écho, liste des fournisseurs autorisés, plafond par tenant, RLS et droits, clé étrangère des exécutions et ligne d'audit sans la définition. Cinq ont survécu : la suppression du verrou consultatif, le remplacement de la config de masquage du tenant par celle par défaut, la correspondance du nom compatible OpenAI, le drapeau ASCII du motif des templates, et le filtre par tenant dans `get()`, que la RLS forcée couvre. Des sondes ont aussi montré qu'une entrée imbriquée sur 3000 niveaux reçoit un 422 et non un 500. Le contrôle a donné une validation sous conditions, avec 5 constats mineurs.

Les correctifs du contrôle final ont fermé les 5. Deux tests de non-régression échouaient sur l'ancien code. Les trois autres tests protègent contre une mutation, et chacun échoue une fois sa mutation appliquée. Le script de mutation complet n'a pas été relancé.

### Constats

| Gravité | Problème | Résultat |
| - | - | - |
| Majeur | La vérification des secrets sautait les clés d'objet. Un secret utilisé comme nom de propriété dans `input_schema` était stocké en clair et renvoyé à chaque viewer et à chaque clé `read`. | Corrigé. Les clés sont analysées aussi et signalées sous le chemin de leur parent, par exemple `input_schema.properties contains a secret`. |
| Mineur | Les corps des 422 reprenaient des valeurs du client : le message de pydantic pour un `type` d'étape invalide le citait, et `loc` contenait les clés choisies par le client dans `properties` et `args`. | Corrigé. Un discriminateur appelable donne le message fixe `type must be llm, tool or branch`, et des validateurs lancés avant l'analyse donnent à `properties` et `args` un message fixe qui ne nomme aucune clé. |
| Mineur | `max_length` sur `properties`, et l'absence totale de limite sur `args`, n'empêchaient pas pydantic de vérifier chaque entrée : une requête de 59 Ko renvoyait 5000 erreurs dans une réponse de 709 Ko. | Corrigé par les mêmes validateurs, qui donnent une seule erreur par table. |
| Mineur | Un segment de chemin après l'id d'étape pouvait commencer par `_`, donc `${steps.plan.__class__.__init__.__globals__}` était accepté dans les templates et les chemins de branche, et stocké pour de bon. | Corrigé. Chaque segment après le premier commence par une lettre ou un chiffre, et le motif des templates est en ASCII seulement (`(?a:...)`). |
| Mineur | L'ordre du plus récent au plus ancien pouvait contredire l'ordre des versions. `created_at` venait du début de la requête, lu avant le verrou qui numérote les versions, donc la liste pouvait afficher la version 1 au-dessus de la version 2. Deux angles l'ont signalé. | Corrigé. Sous le verrou, `created_at` est fixé au moins 1 µs après la version la plus récente de l'agent, donc l'ordre de la liste suit celui des versions. |
| Mineur | Dès qu'il existait des exécutions runtime, un downgrade de 0007 suivi d'un upgrade échouait : leur `workflow_id` ne pointait vers rien, donc la clé étrangère ne pouvait pas revenir. | Corrigé. Le downgrade supprime les exécutions qui ont un `workflow_id`, et leurs spans par cascade, avant de supprimer la clé étrangère et la table. |
| Mineur (contrôle final) | Chaque chaîne passait seule par le moteur de masquage, donc un secret utilisé comme clé du JSON contenu dans un prompt était stocké et renvoyé dans le 201. L'ingestion attrape ce cas. | Corrigé. Chaque chaîne est vérifiée avec les clés du JSON qu'elle contient, via `object_keys`. |
| Mineur (contrôle final) | `retry.on` n'avait pas de longueur maximale : 15000 entrées dans un corps de 45 Ko donnaient 15000 erreurs et une réponse de 2 Mo. | Corrigé. `retry.on` contient au plus 3 entrées. |
| Mineur (contrôle final) | Le test de création simultanée lançait ses deux requêtes l'une après l'autre, donc il passait même sans le verrou consultatif. | Corrigé. Les deux requêtes se rencontrent avant le verrou, et le test échoue sans lui. |
| Mineur (contrôle final) | Aucun test ne montrait que la `redaction_config` propre au tenant s'applique aux définitions, donc la config par défaut pouvait la remplacer avec tous les tests au vert. | Corrigé. Un test définit `denied_keys` avec `PATCH /tenant` et attend un 422 `definition_secret`. |
| Mineur (contrôle final) | Deux branches n'avaient pas de test : le drapeau ASCII du motif des templates et la correspondance du nom système compatible OpenAI vers `openai`. | Corrigé. Un cas accepté couvre le drapeau, et un test de route avec le nom système `azure.openai` couvre la correspondance. |

### Verdict

Le jalon 5, partie 2 (définitions de workflows), est validé : aucun constat critique, et aucun constat majeur encore ouvert. Le jalon 5 dans son ensemble se ferme avec l'étape 5b.

Tests à la fin de l'étape : 1442 réussis, dont 171 dans `tests/runtime`, 95 % de couverture (100 % sur `modules/runtime`), ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- La vérification des secrets repose sur le moteur de masquage heuristique, donc un secret dans un format inconnu peut quand même être stocké dans `workflows.definition` et affiché à tous les lecteurs du tenant.
- Une URL dans un prompt ou dans un argument d'outil est acceptée. Aucun outil v1 n'utilise le réseau.
- La vérification à la création prouve seulement qu'une étape référencée vient plus tôt dans la liste. Une branche peut la sauter, donc le runner de l'étape 5b devra gérer une référence à une étape qui ne s'est pas exécutée.
- Revenir en arrière sur 0007 supprime toutes les exécutions runtime et leurs spans. Il n'en existe aucune avant l'étape 5b.
- Les créations simultanées ne sont testées que dans un seul processus.
- Le module runtime importe `object_keys` depuis le module des exécutions. Le déplacer dans `security/redaction` supprimerait ce lien s'il devient gênant.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalon 5, partie 3 : lancements de workflows (étape 5b)

Date : 2026-12-19

### Périmètre

Étape 5b de la Phase 3 : la route de lancement `POST /workflows/{workflow_id}/runs`, `start_run` et le verrou de lancement par tenant dans `modules/runtime/service.py`, `check_input` dans `definition.py`, et les nouveaux modules `queue.py` (le producteur de l'API), `quotas.py`, `runner.py`, `tools.py` et `reaper.py`. Côté worker, les tâches `agentops.run_workflow` et `agentops.reap_runtime` et la deuxième entrée beat. S'y ajoutent la migration 0008 (l'index `executions_runtime_ended`), la fermeture du producteur dans `main.py` et le refus 409 `counted_in_quota` dans `delete_execution`. Pas encore commité.

L'étape a repris une exécution interrompue, dont le travail a été retrouvé sur le disque presque terminé. Il a été relu au regard des décisions du lead et n'a demandé qu'un correctif : `_resend_batch` renvoyait le nombre de lignes sélectionnées, et renvoie maintenant le nombre de lignes marquées puis envoyées.

### Méthode

Trois relecteurs ont travaillé chacun sous un seul angle : runner, sécurité et quotas. Ils ont signalé 8 constats, qui se ramènent à 7 problèmes distincts, puisque les angles runner et sécurité ont relevé le même. L'angle sécurité l'a classé critique, l'angle runner majeur. Le correcteur les a tous reproduits, et chaque test de non-régression échouait sur l'ancien code avant le correctif.

Le contrôle final a lancé ruff, ruff format check, mypy strict (184 fichiers), la vérification du lockfile uv, le grep des tirets et toute la suite sous couverture : 1540 tests réussis, 95 % de couverture, 99 % sur `modules/runtime` (sa seule ligne manquée est l'`AssertionError` inatteignable après la boucle de nouvelles tentatives) et 100 % sur `worker/`. Il a ensuite lancé 57 mutants sur une copie de travail hors du dépôt. Chacun des 7 correctifs, une fois défait, a fait échouer un test. Les règles centrales aussi : seulement des ids dans le message, mise en file après le commit, annulation, vérifications des quotas au POST et dans la tâche avec leur borne `>=`, échéance, les deux timeouts d'étape, `retry.on`, formule du backoff et `retry_after_s`, aucune nouvelle tentative au delà de l'échéance, références sautées, sauts de branche, JSON dans les templates, égalité JSON, masquage et chiffrement des spans, de la sortie et de l'entrée, liste d'autorisation pendant le lancement, intervalle de renvoi des lancements en attente, délai de grâce de l'échéance, filtre d'origine de la tâche de nettoyage sdk, aucun import de Celery au démarrage de l'API, isolation par tenant des tâches de nettoyage, 202 après une mise en file ratée, 503 sans broker, vérifications de l'entrée et hygiène des logs. Quatre règles centrales ont survécu : la réclamation limitée à PENDING, la condition RUNNING des écritures terminales, le verrou consultatif et l'ordre des deux lots de la tâche de nettoyage. Quelques autres survivants étaient des filtres que les tests ne peuvent pas distinguer : des conditions sur l'origine et sur `created_at` déjà impliquées par la jointure sur le workflow et par `last_event_at`, les revérifications dans les `UPDATE`, qui ne comptent qu'en cas de course, et le résultat de la réclamation lors d'une relivraison, que la lecture de statut attrape de toute façon. Le contrôle a fait échouer l'étape sur deux trous majeurs dans les tests, et a trouvé deux problèmes mineurs.

Les correctifs du contrôle final ont fermé les 4. Le contournement des quotas a reçu un test de non-régression qui échouait d'abord (le DELETE répondait 204). Les trois autres correctifs sont des tests, et chacun échoue sous le mutant qu'il vise : la réclamation qui accepte RUNNING, le `_finish` sans sa condition RUNNING, le verrou consultatif remplacé par une opération vide, et le lot de renvoi lancé avant le lot d'échec. Seuls ces 4 mutants ont été relancés, pas le script entier.

### Constats

| Gravité | Problème | Résultat |
| - | - | - |
| Critique | Les templates rendus n'avaient pas de plafond de taille. Un argument de template de 4096 caractères contient quelques centaines de copies de `${steps.a.output}`, donc une définition courte, acceptée à la création, faisait croître la sortie de façon exponentielle d'une étape à l'autre. Les angles runner et sécurité l'ont tous deux signalé. | Corrigé. `_render` calcule la taille finale avant de construire le texte et fait échouer le lancement avec `template_too_large` au delà de 65536 caractères (`MAX_RENDERED_CHARS`). Un template d'exactement 65536 caractères s'exécute toujours. |
| Mineur | Une annulation arrivée pendant une tentative qui échouait ensuite avec un type relançable recevait quand même un span `retry`, dont le recalcul déplaçait `last_event_at` sur la ligne CANCELLED, et un backoff complet allant jusqu'à 240 s avant la lecture de statut suivante. | Corrigé. Le statut est relu avant le span `retry` et l'attente. |
| Mineur | La vérification à la création acceptait n'importe quel chemin `steps.<earlier id>...`, alors que le runner a besoin de `steps.<id>.output`. `${steps.search}`, `${steps.search.count}` ou un chemin de branche `steps.search.count` passaient la création et faisaient échouer chaque lancement. | Corrigé. La création exige `output` comme deuxième segment. Une fixture de test qui utilisait `${steps.plan.text}` utilise maintenant `.output`, comme dans `architecture.md`. |
| Mineur | Le runner ne vérifiait jamais `tenants.deleted_at`. Après `DELETE /tenant`, un message en file ou relivré réclamait quand même la ligne, appelait le fournisseur avec les clés du serveur et écrivait des spans. | Corrigé. La réclamation et chaque lecture de statut exigent un tenant actif. Un message en file ne change rien, et un lancement en cours s'arrête à sa lecture de statut suivante. |
| Mineur | Les fenêtres journalières comptaient la dépense par `created_at`, donc un lancement créé avant minuit UTC et exécuté après n'était comparé à aucune fenêtre. | Corrigé. La consommation compte chaque lancement runtime ouvert et chaque lancement runtime terminé depuis 00:00 UTC, chacun en entier. |
| Mineur | Avec le broker en marche et les workers arrêtés, la tâche de nettoyage des lancements en attente envoyait un nouveau message par ligne PENDING toutes les 5 minutes, sans fin, soit environ 288 par ligne et par jour. | Corrigé. Un lancement PENDING de plus d'une heure (`PENDING_MAX_AGE`) échoue en `not_started`, et le lot d'échec passe avant le lot de renvoi. Les messages n'ont toujours pas d'`expires`, car un arriéré plus long que l'expiration empêcherait tout lancement de démarrer. |
| Mineur | Aucun index ne contenait `origin`, donc la requête des quotas, lancée sous le verrou par tenant et avant chaque tentative llm, lisait toutes les exécutions du jour du tenant, sdk comprises. | Corrigé. La migration 0008 ajoute l'index partiel `executions_runtime_ended` sur `(tenant_id, ended_at) WHERE origin = 'runtime'`, et un test vérifie avec EXPLAIN que la requête l'utilise. |
| Majeur (contrôle final) | Aucun test ne protégeait deux règles centrales : la réclamation au démarrage est limitée à PENDING, et les écritures terminales exigent RUNNING. Une réclamation qui accepterait RUNNING relancerait un workflow relivré et dépenserait une seconde fois, et un `_finish` sans sa condition écraserait une annulation ou une tâche de nettoyage par COMPLETED. | Corrigé avec deux tests : une relivraison pendant un lancement renvoie None avec une seule requête au fournisseur et un seul span, et une annulation pendant la dernière tentative laisse la ligne CANCELLED sans sortie. |
| Majeur (contrôle final) | Le test de lancements simultanés se rencontrait avant le verrou consultatif, donc les deux requêtes passaient encore chacune leur tour et le test réussissait sans le verrou. | Corrigé. Les deux requêtes se rencontrent maintenant après la lecture de la consommation, et le test échoue sans le verrou. |
| Mineur (contrôle final) | La consommation est additionnée sur les lignes présentes, et les admins peuvent supprimer des exécutions : un admin pouvait donc supprimer les lancements du jour pour contourner un plafond journalier que seul un owner peut fixer. | Corrigé. `DELETE /executions/{id}` répond 409 `counted_in_quota` pour une exécution runtime ouverte ou terminée depuis 00:00 UTC, et un id inconnu reçoit toujours un 404. Les lancements terminés avant aujourd'hui et les exécutions sdk se suppriment comme avant. |
| Mineur (contrôle final) | Aucun test ne couvrait l'ordre des deux lots de la tâche de nettoyage, donc une ligne au delà de `PENDING_MAX_AGE` pouvait recevoir un dernier message avant d'échouer. | Corrigé. Un test lance un passage juste après les deux limites et attend aucun message et une ligne FAILED `not_started`. |

### Verdict

Le jalon 5, partie 3 (lancements de workflows), est validé : le seul constat critique est corrigé, et aucun constat majeur n'est encore ouvert.

Tests à la fin de l'étape : 1544 réussis, dont 271 dans `tests/runtime`, 95 % de couverture (4886 instructions, 239 manquées ; 99 % sur `modules/runtime` et 100 % sur `worker/` au contrôle final), ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- Aucun vrai worker Celery ni aucun vrai broker n'a tourné pendant cette étape. Le producteur et les envois sont testés avec des faux et `apply()` en mode eager.
- Les quotas journaliers sont vérifiés avant chaque appel llm, donc les appels en cours peuvent dépasser un plafond, d'un appel au plus par lancement en cours.
- Un lancement qui passe minuit compte en entier le jour où il se termine, donc ce qu'il a dépensé avant minuit compte deux fois.
- Le 429 `quota_exceeded` ne porte pas de `Retry-After`, contrairement à la convention des autres réponses 429.
- Un worker qui meurt en plein lancement laisse la ligne en RUNNING jusqu'à ce que la tâche de nettoyage du runtime la fasse échouer, `deadline_s + 60` s après son démarrage.
- Un lancement en cours au moment où son tenant est supprimé reste en RUNNING, parce que les deux tâches de nettoyage sautent les tenants supprimés.
- La tâche de nettoyage du runtime écrit `error_type` sans message d'erreur.
- Le test de l'index des quotas ne lit le plan que sur une table vide.
- Le script de mutation complet n'a pas été relancé après les correctifs du contrôle final.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalon 5 : verdict

Le jalon 5 (intégrations LLM externes) est validé et fermé. Ses trois parties sont validées : les intégrations des fournisseurs, les définitions de workflows et les lancements de workflows. Le seul constat critique du jalon, la taille des templates dans la partie 3, est corrigé et couvert par des tests, et aucun constat majeur n'est ouvert. L'évaluateur `llm_judge` arrive en Phase 5 et n'est pas couvert par ce jalon.
