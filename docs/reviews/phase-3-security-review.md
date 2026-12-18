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
