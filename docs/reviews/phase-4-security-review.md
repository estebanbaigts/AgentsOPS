# Phase 4 : revue de sécurité

Ce document couvre la revue de sécurité de la Phase 4, le SDK Python. La Phase 4 n'a pas de jalon numéroté dans [security-model.md](../security-model.md#jalons-de-revue-de-sécurité), mais chaque étape passe la même revue qu'un jalon : l'étape 1 (cœur du SDK), l'étape 2 (transport) et l'étape 3 (intégration contre le vrai backend). La revue se ferme avec l'étape 3.

## Étape 1 : cœur du SDK

Date : 2026-12-20

### Périmètre

Étape 1 de la Phase 4 : le package `sdk/` (`pyproject.toml`, `uv.lock` et `src/agentops` : `client.py`, `trace.py`, `context.py`, `ids.py`, `serialize.py`, `redaction.py`, `events.py` et `queue.py`), ses tests dans `sdk/tests`, et les tests de contrat côté backend dans `backend/tests/sdk_contract` (`test_ingest_contract.py` et `test_redaction_parity.py`). Aucune dépendance n'a été ajoutée au backend. Commits : 8d75320 (code) et 2cb7ce1 (docs).

Rien n'est encore envoyé. Le transport, ses nouvelles tentatives et le découpage sur 413 arrivent à l'étape 2.

### Méthode

Trois relecteurs ont travaillé chacun sous un seul angle : le contrat du serveur, la sécurité et la robustesse. Ils ont signalé 16 constats, qui se ramènent à 15 problèmes distincts, puisque les angles sécurité et robustesse ont relevé le même. Sept sont majeurs et aucun n'est critique. Le correcteur a écrit un test de non-régression pour chaque constat et l'a vu échouer sur l'ancien code avant le correctif. La seule exception est le test backend `test_hostile_values_are_still_accepted`, qui n'a pas tourné contre l'ancien SDK ; il couvre les cas que les relecteurs ont prouvés avec du code jetable.

Le contrôle final a lancé ruff, ruff format check, mypy strict, la vérification du lockfile uv et la suite sous couverture dans `sdk/`, sur Python 3.15.2 et sur 3.10 (149 tests à ce moment-là), puis les mêmes vérifications et toute la suite backend (1645 tests). Il a mesuré environ 47 µs par span avec `redact=True` et un payload réaliste. Il a ensuite désactivé chaque règle dans une copie jetable du SDK, 93 mutants côté SDK plus quelques autres côté backend, et a lancé la suite du SDK et, quand c'était utile, la suite de contrat du backend. La plupart des correctifs et les règles centrales ont été détectés, entre autres les vérifications de la clé et la clé dans les logs, le garde-fou sur le HTTP non sécurisé, le loopback par préfixe et par casse, les userinfo, les exceptions avalées ou enveloppées, la liaison du contexte (une variable globale fait échouer `gather`), l'appariement, les spans ouverts fermés en `unset`, le masquage avant la troncature, le plafond de 256 KiB, le comptage des éléments abandonnés par la file, l'annulation, le span d'erreur, les cycles, la profondeur, NaN, les bytes, les bornes numériques et les vérifications de parité. Les survivants qui étaient de vrais trous dans les tests sont devenus cinq des constats du contrôle : la clé dans `repr`, les secrets dans les noms, les surrogates dans les messages d'erreur, la moitié du correctif sur la fermeture dans le désordre et les constantes de parité. Six mutants étaient équivalents. Un autre a survécu sans être un défaut : remplacer `put_nowait` par `put(timeout=0.01)` passe tous les tests, donc aucun test ne prouve que l'appel ne bloque jamais. Des sondes contre un vrai `POST /api/v1/ingest` ont confirmé deux autres problèmes. Le contrôle a validé l'étape avec 8 constats mineurs.

Les correctifs du contrôle final ont fermé les 8. Chaque test de non-régression échouait sur l'ancien code, ou sous le mutant qu'il vise, et chaque mutant a été retiré après son passage.

### Constats

| Gravité | Problème | Résultat |
| - | - | - |
| Majeur | Le SDK envoyait des valeurs que le serveur refuse : NUL dans les métadonnées ou les attributs, surrogates isolés, et secrets utilisés comme clés de dict. Sur l'élément d'exécution, une seule mauvaise valeur faisait répondre `unknown_execution` au serveur pour chaque span suivant et pour la clôture, donc toute la trace était perdue. | Corrigé. Une passe de nettoyage, lancée seulement quand le texte JSON montre un problème, remplace les surrogates isolés partout et NUL dans les métadonnées et les attributs. Le texte des erreurs remplace aussi les surrogates. Avec le masquage actif, une clé qui contient un secret devient le marqueur, suivi de ` #n` pour garder des clés uniques, y compris dans le JSON contenu dans des chaînes. |
| Majeur | Les noms des traces, des spans, de `llm_call` et de `log_event` partaient tels quels, alors que le serveur exige 1 à 100 caractères imprimables après nettoyage des espaces de bord. Un nom vide, un caractère de contrôle, un nom trop long ou une valeur qui n'est pas une chaîne faisait rejeter l'élément. | Corrigé. `clean_name` retire les caractères non imprimables et les surrogates, masque les secrets, nettoie les espaces de bord, coupe à 100 caractères et se replie sur `"unnamed"`. Un nom de trace vide est retiré, et un `agent_name` invalide donne une trace factice avec un WARNING. |
| Majeur | Les attributs allaient sur l'élément de début et sur celui de fin, et le serveur garde la première valeur stockée pour une clé : un `set_attribute` après le début, ou les attributs d'un `tool_result` qui ferme un appel, étaient perdus. | Corrigé. Les attributs ne vont que sur l'élément qui termine le span. |
| Majeur | Le repr d'un objet simple était coupé à 1000 caractères avant le masquage : un identifiant à cheval sur la coupe perdait sa fin, ne correspondait plus aux détecteurs et partait en clair. | Corrigé. Un repr long est masqué avant d'être coupé. |
| Majeur | Les NamedTuples devenaient de simples listes et perdaient le nom de leurs champs, donc le masquage par clé (`password`, `token`, `session`...) ne pouvait jamais s'y appliquer. | Corrigé pour NamedTuple et `SimpleNamespace`, qui passent maintenant par leur forme dict. Les objets simples passent toujours par `repr`, avec les seuls détecteurs. |
| Majeur | `to_json()`, documenté comme ne levant jamais d'exception, pouvait en lever : un entier de plus de 4300 chiffres, une sous-classe de liste dont `__iter__` lève une exception, un `__getattr__` qui en lève une. | Corrigé. Chaque nœud se replie sur son repr en cas d'erreur, les entiers de plus de 14000 bits deviennent un marqueur, les sous-classes de float passent par `float()`, et `prepare` dans son ensemble se replie sur `[agentops:unrepresentable]`. |
| Majeur | La détection des cycles ne regardait que les ancêtres et rien ne bornait le total : des sous-listes partagées comme `x = [x, x]` répété n fois se développaient en 2^n nœuds et bloquaient l'hôte. | Corrigé. Un budget de 200000 nœuds arrête les conteneurs sur `[agentops:max_nodes]`. Le test bloquait sur l'ancien code. |
| Mineur | Quand des spans se fermaient dans le désordre, la remise à zéro rétablissait un span déjà fermé, et chaque span suivant le prenait pour parent. | Corrigé. Un span ne remet le contexte à zéro que s'il est le span courant, puis remonte jusqu'à l'ancêtre ouvert le plus proche. |
| Mineur | Un générateur arrêté plus tôt par son consommateur levait `GeneratorExit`, enregistré comme une erreur avec une stack, et la trace finissait en FAILED. | Corrigé. Le span se termine en `ok` et la trace en COMPLETED, sans span d'erreur. |
| Mineur | Le plafond de 256 KiB était mesuré sur du JSON compact, alors que le serveur mesure les métadonnées et les attributs avec l'espacement de jsonb et les flottants en virgule fixe : des valeurs que le SDK laissait passer étaient coupées par le serveur. | Corrigé. Les métadonnées et les attributs sont mesurés avec `", "` et `": "`, plus le surcoût de la virgule fixe quand un exposant apparaît. |
| Mineur | Un `latency_ms` fini mais énorme levait `OverflowError`, et tout le `llm_call` était abandonné avec ses tokens et son coût. | Corrigé. La latence est plafonnée à 7 jours. |
| Mineur | `repr(client)` et `client.endpoint` montraient l'endpoint brut, identifiants et `?token=` compris, même quand le garde-fou l'avait refusé. Les angles sécurité et robustesse l'ont tous deux signalé. | Corrigé. `endpoint` n'est défini qu'après validation et vaut `''` sinon, y compris sur un client désactivé pour une autre raison. |
| Mineur | Le garde-fou vérifiait l'URL après que `urlsplit` avait retiré sans rien dire la tabulation, CR et LF, mais gardait la chaîne brute : un tel endpoint passait pour du loopback. | Corrigé. Tout caractère de 0x00 à 0x20, ou 0x7f, est refusé avant le parsing, avec une ERROR. |
| Mineur | Environ 150 µs par span avec un payload réaliste et `redact=True`, trois fois le budget de 50 µs, presque entièrement dans 14 recherches regex par chaîne. | Corrigé. `classify` est mis en cache, les chaînes de moins de 13 caractères sautent les détecteurs, et un préfiltre (des indices littéraux plus 4 regex sans risque de retour arrière) passe en premier ; les tests de parité montrent les mêmes résultats. 60 à 66 µs dans le passage du correcteur, environ 47 µs au contrôle final. |
| Mineur | Entrer deux fois dans le même span écrasait son jeton de contexte, laissait le span courant pointer vers un span fermé et dupliquait des éléments. | Corrigé. Une deuxième entrée est ignorée avec un WARNING, et sa sortie ne fait rien. |
| Mineur (contrôle final) | `error.type` était le nom brut de la classe. Un nom vide ou blanc, ou qui contenait un saut de ligne ou un contrôle bidi, faisait rejeter la fin du span et la clôture, et l'exécution restait en RUNNING jusqu'à la tâche de nettoyage. | Corrigé. Le type perd les caractères qu'un nom perd, sans masquage, puis est nettoyé de ses espaces de bord et coupé à 128 caractères, avec `"Error"` en repli. Le chemin d'erreur de `llm_call` passe par le même code. |
| Mineur (contrôle final) | `agent_id` n'était pas validé. Une valeur qui n'est pas un UUID faisait rejeter l'élément d'exécution, puis chaque élément de la trace avec `unknown_execution`, sans aucun WARNING. | Corrigé. Il est lu comme un UUID, et une mauvaise valeur donne une trace factice avec un WARNING. |
| Mineur (contrôle final) | Le test de la clé dans `repr`, `str` et les logs utilisait un endpoint refusé : le client était désactivé et ne gardait jamais la clé. Un `repr` qui affichait la clé passait tous les tests. | Corrigé. Le test utilise un client actif et échoue sous ce mutant. |
| Mineur (contrôle final) | Aucun test ne couvrait le masquage des secrets dans les noms. Le retirer laissait tout passer, alors que le serveur rejette un tel nom. | Corrigé. Un nom qui contient un secret figure dans le test des noms du SDK et dans le test backend des valeurs hostiles, et les deux échouent sous le mutant. |
| Mineur (contrôle final) | Aucun test ne levait d'exception dont le message contient un surrogate isolé. Sans le remplacement, `_close` et `_finish` échouaient avec `UnicodeDecodeError` et la clôture était perdue. | Corrigé. Un nouveau test lève `ValueError("caf\udce9")` dans un span et dans une trace, puis vérifie les deux clôtures FAILED et les stacks. |
| Mineur (contrôle final) | Seule la moitié remontée du correctif sur la fermeture dans le désordre était testée. Sans la vérification du span courant, fermer un span externe remettait le contexte à zéro sous un span interne encore ouvert. | Corrigé. Le test ouvre un span entre les deux sorties et vérifie que son parent est le span interne. |
| Mineur (contrôle final) | Le test de parité ne comparait que la liste de blocage et les motifs des détecteurs. Les constantes scalaires pouvaient dériver avec tous les tests au vert. | Corrigé. Il compare aussi `_BENIGN_SUFFIXES`, `_CONTEXT_WORDS`, `_CONTEXT_CHARS`, `_MIN_ENTROPY`, `_CUT_TOKEN_CHARS`, `_CUT_TOKEN.pattern`, `MAX_STRING_SCAN_BYTES` et `MAX_DEPTH`. |
| Mineur (contrôle final) | `test_redaction_parity.py` contenait la clé d'exemple AWS en littéral, contre la règle qui veut que les faux secrets des tests soient construits par concaténation. | Corrigé. Elle vaut maintenant `"AKIA" + "IOSFODNN7EXAMPLE"`, et un grep ne trouve aucune clé AWS ou Stripe en littéral dans les tests du SDK et de contrat. |

### Verdict

L'étape 1 (cœur du SDK) est validée : aucun constat critique, et aucun constat majeur encore ouvert. La revue de la Phase 4 reste ouverte jusqu'à l'étape 3.

Tests à la fin de l'étape : 158 tests SDK réussis sur Python 3.15.2 et sur 3.10, 99 % de couverture de `src/agentops` ; 1645 tests backend réussis, dont 101 dans `tests/sdk_contract` ; ruff, ruff format check et mypy strict sans erreur sur les deux packages.

### Risques résiduels

- Rien n'est encore envoyé. `flush()` et `shutdown()` ne font rien, donc un client utilisé avant l'étape 2 remplit sa file puis abandonne des éléments.
- Un secret contenu dans `agent_name` n'est pas masqué : le serveur refuse l'élément d'exécution et perd la trace.
- Les objets simples passent par `repr`, donc le masquage par clé ne voit jamais leurs champs.
- Les règles embarquées sont seulement celles par défaut du serveur : pas de détection des emails ni des numéros de téléphone, pas de clés propres au tenant.
- Aucun test ne prouve que la mise en file ne bloque jamais.
- `test_vendored_detectors_stay_linear_on_one_mib` a échoué une fois lors d'un passage complet sur une machine chargée, puis a réussi seul et dans trois autres passages complets. C'est un test de temps.
- Les tests de contrat côté backend trouvent le SDK dans `../sdk/src` par chemin relatif, donc déplacer le SDK les casse.
- Le script de mutation complet n'a pas été relancé après les correctifs du contrôle final.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Étape 2 : transport du SDK

Date : 2026-12-21

### Périmètre

Étape 2 de la Phase 4 : `sdk/src/agentops/transport.py` (nouveau), `client.py`, la suppression de `queue.py` (son point de collecte est passé dans le transport), les tests dans `sdk/tests` (`test_transport.py` est nouveau, `conftest.py`, `test_client.py` et `test_trace.py` ont changé), `sdk/README.md`, et le test de contrat côté backend `backend/tests/sdk_contract/test_ingest_contract.py`. L'utilisateur a retiré les options `batch_size` et `max_batch_bytes` le 2026-12-21, donc les limites des lots sont des constantes fixes. Aucune dépendance n'a été ajoutée. Commits : 1ddfa1e (code) et 6c8a5b3 (docs).

Les tests d'intégration contre le vrai backend arrivent à l'étape 3.

### Méthode

Trois relecteurs ont travaillé chacun sous un seul angle : le protocole d'ingestion, le cycle de vie du thread et la sécurité. Ils ont signalé 13 constats, qui se ramènent à 12 problèmes distincts, puisque les angles cycle de vie et sécurité ont tous deux vu qu'un serveur qui envoie les octets au compte-gouttes pouvait retenir le thread d'envoi. Six sont majeurs et aucun n'est critique. Le correcteur a reproduit les 13, écrit un test de non-régression pour chacun et l'a vu échouer sur l'ancien code avant le correctif.

Le contrôle final a lancé ruff, ruff format check, mypy strict, la vérification du lockfile uv et la suite sous couverture dans `sdk/` (241 tests à ce moment-là), sur Python 3.10 et dans un passage isolé sous 3.13, puis les mêmes vérifications et toute la suite backend (1646 tests). Il a appliqué 68 mutants à une copie jetable du SDK : 59 ont été détectés, parmi lesquels chaque correctif et chaque règle centrale (la coupe en octets, la répétition de l'élément d'exécution et sa position, les bornes du cache, les règles de nouvelle tentative et les formes de `Retry-After`, le découpage sur 413, l'arrêt sur 401 et 403, `follow_redirects`, le hook de fork, le finaliseur, le timer du délai total, l'absence de proxy pour http). Deux survivants étaient équivalents, un (les statistiques sans le verrou) ne peut pas être testé de façon déterministe, et six étaient de vrais trous dans les tests. De bout en bout, il a lancé le SDK contre uvicorn et une base de test : trois traces, dont une avec 150 événements pour franchir la coupe à 100 éléments, ont donné `flush(timeout=15)` = `True`, `{"sent": 161, "dropped": 0, "rejected": 0, "retried": 0}` et trois POST d'ingestion répondus en 200. Un second processus qui n'appelait jamais `flush` a vu sa trace envoyée par le hook `atexit`. La relecture avec une clé de lecture a montré les statuts attendus, `ValueError` comme type d'erreur, les tokens et 150 spans, et aucune chaîne `aok_` n'est apparue dans le log du serveur. Le contrôle a validé l'étape avec 5 constats mineurs.

Les correctifs du contrôle final en ont fermé quatre, chaque test de non-régression vu en échec d'abord ou sous son mutant, et ont laissé le cinquième à l'utilisateur. Le lead a supprimé le fichier avant le commit (voir l'étape 3).

### Constats

| Gravité | Problème | Résultat |
| - | - | - |
| Majeur | L'élément d'exécution répété n'était pas compté dans la limite de 900_000 octets quand il ouvrait un nouveau lot : un gros span partait avec lui, recevait un 413 et était perdu. | Corrigé. Quand un lot vide ne peut pas contenir l'élément avec sa répétition, l'élément part sans la répétition, puisqu'un lot précédent a porté l'élément d'exécution. |
| Majeur | Sur macOS, un enfant forké qui envoyait quoi que ce soit pouvait planter avec SIGSEGV : son nouveau thread construisait un `httpx.Client` qui cherchait les proxys système, ce qui n'est pas compatible avec fork. | Corrigé. Le proxy est résolu une fois, à la construction du client, et le thread utilise son propre `httpx.HTTPTransport`, donc httpx ne cherche jamais les proxys dans le thread ni dans un enfant. Le test de fork n'a plus besoin du contournement `no_proxy`. |
| Majeur | Quand le thread ne démarrait pas (`RuntimeError`, par exemple à la limite de pids d'un conteneur), le client gardait pour de bon le thread non démarré et perdait des éléments sans les compter. | Corrigé. Le thread n'est conservé qu'une fois démarré. Sinon l'élément est abandonné et compté avec un WARNING, et l'élément suivant réessaie. |
| Majeur | Un client abandonné sans `shutdown()` n'était jamais collecté par le ramasse-miettes, puisque le thread le gardait : il perdait un thread et un pool de connexions. | Corrigé. Le transport a son propre ensemble d'avertissements uniques et ne garde jamais le client, et un `weakref.finalize` met un marqueur d'arrêt en file : le thread envoie ce qui est en file, puis s'arrête. |
| Majeur | `request_timeout` ne borne que chaque lecture sur le socket, donc un serveur ou un proxy qui envoyait les octets au compte-gouttes retenait pendant des heures l'unique thread d'envoi, et chaque lot derrière lui. Les angles cycle de vie et sécurité l'ont tous deux signalé. | Corrigé. Chaque requête a un délai total de trois fois `request_timeout`. Un timer ferme le client HTTP, la requête compte comme un `ReadTimeout` et repart sur un nouveau client. |
| Majeur | Avec `trust_env` à sa valeur par défaut, `HTTP_PROXY`, `HTTPS_PROXY` ou `ALL_PROXY` faisaient passer une requête http en clair, clé comprise, par un proxy, endpoints loopback compris. | Corrigé. Les proxys ne s'appliquent qu'aux endpoints `https://`. |
| Mineur | `_shutdown_all` arrêtait les clients l'un après l'autre sur un seul budget de 2 s, donc un endpoint injoignable le consommait entièrement et les clients suivants perdaient leurs éléments. | Corrigé. Il met un marqueur de flush dans chaque client, les attend tous face à une seule échéance, puis arrête chacun avec le temps restant. |
| Mineur | Le hook de fork ramenait à la vie des clients que le parent avait arrêtés, ou stoppés après un 401 ou un 403, donc une clé refusée était renvoyée depuis chaque enfant. | Corrigé. Un client arrêté reste arrêté dans l'enfant. |
| Mineur | `shutdown(timeout)` donnait tout le délai à `flush`, donc après un timeout du flush, le join recevait 0 s et `shutdown` rendait la main avant que le dernier lot soit compté. | Corrigé. Le join reçoit toujours au moins 0.1 s après l'arrêt. |
| Mineur | Le cache d'exécution n'était borné qu'en nombre et gardait les dicts des éléments, donc des éléments d'exécution de 256 KiB chacun pouvaient remplir des gigaoctets. | Corrigé. Il ne garde que les octets encodés et il est aussi borné à 64 MiB (`MAX_TRACE_BYTES`). |
| Mineur | Un endpoint terminé par un `?` ou un `#` seul passait le garde-fou, et le chemin `/api/v1/ingest` devenait alors sa query ou son fragment. | Corrigé. Le garde-fou refuse tout endpoint qui contient `?` ou `#`. |
| Mineur | Un index rejeté valant le JSON `true` passait la vérification d'entier comme index 1, donc un 200 hostile pouvait faire compter un vrai élément comme rejeté. | Corrigé. La vérification est `type(index) is not int`, et une telle réponse est illisible. |
| Mineur (contrôle final) | Dans un enfant forké, le finaliseur du transport parent restait attaché au client. Collecter le client dans l'enfant mettait un marqueur d'arrêt sur la file du parent, dont le verrou pouvait rester pris pour toujours, et l'enfant se bloquait. | Corrigé. Le client garde le handle du finaliseur et le détache avant que l'enfant construise son nouveau transport. Un test avec un vrai `os.fork()` se bloquait avant le correctif. |
| Mineur (contrôle final) | Une exception inattendue pendant l'envoi d'un lot faisait perdre ce lot sans le compter, donc `stats()` sous-comptait. | Corrigé. La garde se trouve dans `_deliver`, donc chaque moitié d'un découpage sur 413 est comptée séparément ; le lot compte dans `dropped` avec un WARNING par type d'exception. |
| Mineur (contrôle final) | Le plafond de lecture de 64 KiB s'appliquait aux octets décodés après chaque morceau, donc une réponse gzip d'environ 300 KB faisait allouer environ 82 MB au thread d'envoi. L'en-tête `Accept-Encoding: identity` n'avait aucun test. | Corrigé. Un 200 ou un 422 avec un `Content-Encoding` autre qu'identity n'est jamais lu, et son lot est abandonné. L'en-tête est maintenant vérifié par un test. |
| Mineur (contrôle final) | Six mutants d'un comportement requis ont survécu : la coupe à exactement 100 éléments, la vérification des 100 éléments avec une répétition, le plafond de lecture, l'en-tête identity, l'enregistrement `atexit` et le timeout du shutdown. | Corrigé. Un test pour chacun, parmi lesquels un sous-processus qui sort sans `flush` et un cas à 101 éléments qui sort en lots de 1, 99 et 2. Chaque nouveau test détecte son mutant. |
| Mineur (contrôle final) | Un fichier non suivi dans `sdk/` contient des clés d'API de test et un jeton d'accès, et aucune règle d'exclusion ne le couvre, donc un `git add` trop large le commiterait. | Supprimé par le lead avant le commit. Ses clés appartenaient à un tenant jetable de la base de test locale. |

### Verdict

L'étape 2 (transport du SDK) est validée : aucun constat critique, et aucun constat majeur encore ouvert. La revue de la Phase 4 reste ouverte jusqu'à l'étape 3.

Tests à la fin de l'étape : 248 tests SDK réussis (le venv du SDK tourne sous Python 3.10.22, et un passage isolé sous 3.10 réussit aussi), 99 % de couverture de `src/agentops` (transport 98 %) ; 1646 tests backend réussis, dont 102 dans `tests/sdk_contract` ; ruff, ruff format check et mypy strict sans erreur sur les deux packages.

### Risques résiduels

- Les lots partent dans l'ordre de la file, donc un lot en cours de nouvelle tentative retient ceux qui le suivent, plusieurs minutes avec les valeurs par défaut pendant une panne.
- Les variables de proxy sont lues une seule fois, à la construction du client, et `NO_PROXY` suit les règles d'urllib au lieu de celles de httpx.
- Le timer du délai total ferme le socket depuis un autre thread, ce qui laisse une course très étroite de CPython sur la réutilisation du descripteur de fichier.
- Une réponse avec un `Content-Encoding` autre qu'identity fait abandonner son lot.
- Au delà de 10_000 traces ouvertes ou de 64 MiB d'éléments d'exécution, les traces les plus anciennes perdent l'élément d'exécution répété.
- Une exception levée pendant l'ajout d'un élément encodé à un lot le ferait perdre sans le compter ; aucun chemin du code actuel ne lève d'exception à cet endroit.
- `test_vendored_detectors_stay_linear_on_one_mib[sk-]` a échoué une fois sur Python 3.15 pendant l'étape, puis a réussi deux fois seul. C'est le test de temps de l'étape 1, auquel le transport ne touche pas.
- Les scripts jetables des relecteurs n'ont pas été relancés après les correctifs ; les tests de non-régression couvrent les mêmes cas.

Le risque « rien n'est encore envoyé » de l'étape 1 est fermé. La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Étape 3 : intégration contre le vrai backend

Date : 2026-12-21

### Périmètre

Étape 3 de la Phase 4 : `backend/tests/sdk_contract/test_live_server.py` (nouveau). La roadmap prévoyait ces tests contre le backend dockerisé, mais le backend n'a pas encore d'image. Le 2026-12-21, l'utilisateur a donc choisi de les lancer contre un vrai serveur uvicorn sur 127.0.0.1, avec le Postgres et le Redis de la stack compose de dev. Le passage contre l'image docker arrive avec la phase infra. Aucun code du SDK ni du backend n'a changé. Commit : e436735 (tests), puis le commit qui ajoute cette section.

### Méthode

Le lead a écrit et relu les tests sans workflow, parce que l'étape ajoute un seul fichier de tests et aucun code de production. Une fixture de module lance le backend avec uvicorn dans un sous-processus, sur un port loopback libre, contre la base de test, avec les mêmes peppers et la même clé maître que l'application en processus : les clés créées par les fixtures de test marchent donc sur le serveur. Elle attend `/api/v1/readyz` et arrête le serveur à la fin. Il y a quatre tests :

- Les trois traces du test de contrat, plus une trace avec 150 événements et 8 spans d'environ 200 Ko chacun, soit environ 1,6 Mo en tout. `flush` renvoie `True`, et rien n'est rejeté, abandonné ni renvoyé. La relecture montre les statuts, les types d'erreur, les tokens, le coût, l'arbre de spans et les 158 spans de la grosse trace. Le log du serveur ne contient aucun 413.
- Un processus qui se termine sans `flush` : le hook `atexit` envoie sa trace, le processus se termine en moins de 15 s, et la trace se relit en COMPLETED.
- Un processus qui plante avec `os._exit` dans un span, juste après un `flush` : la trace reste RUNNING jusqu'à ce que `reap_abandoned` la passe en échec avec `abandoned`.
- Une clé bien formée que le serveur ne connaît pas : le SDK reçoit un 401, arrête d'envoyer, ne renvoie rien et compte ses 4 éléments comme abandonnés.

Chaque test vérifie aussi que sa clé n'apparaît jamais dans le log du serveur. Pour vérifier la garde sur la coupe en octets, le lead a monté `MAX_BATCH_BYTES` à 5_000_000 dans le SDK : le premier test a échoué sur un 413 dans le log du serveur. Monter `MAX_BATCH_ITEMS` à 10_000 n'a rien fait échouer, ce qui est attendu : le serveur accepte jusqu'à 500 éléments, et les tests unitaires couvrent la coupe à 100. Le fichier du SDK a été remis en place et vérifié intact. Les quatre tests sont passés trois fois de suite.

### Constats

Aucun constat : face au vrai serveur, le SDK s'est comporté comme le disent les tests unitaires et de contrat.

Une correction sur l'étape 2 : le contrôle final avait laissé `sdk/keys.json`, avec les clés et le jeton d'accès d'un tenant jetable de la base de test locale. Le lead l'a supprimé avant le commit de l'étape 2, donc il n'est jamais arrivé dans le dépôt.

### Verdict

L'étape 3 est validée. Les étapes 1 et 2 l'étaient déjà, donc la revue de sécurité de la Phase 4 est close : aucun constat critique, et aucun constat majeur encore ouvert. Le point de contrôle de fin de phase revient à l'utilisateur.

Tests à la fin de l'étape : 248 tests SDK, inchangés ; 1650 tests backend qui passent, dont 106 dans `tests/sdk_contract` ; ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- Les tests d'intégration tournent contre uvicorn, pas contre une image docker du backend, qui n'existe pas encore. La phase infra devra les lancer contre l'image.
- Ils ont besoin de la stack compose de dev et d'un port loopback libre, comme le reste de la suite backend a besoin de la stack.
- Le test des exécutions abandonnées appelle `reap_abandoned` directement avec une horloge avancée de 31 minutes, pas par Celery beat.
- Les risques résiduels des étapes 1 et 2 tiennent toujours.
