# Journal de développement

Chaque unité de travail ajoute une entrée. Les hashs de commit sont ajoutés une fois le commit créé.

## 2026-12-03, phase 1 : architecture

- Tâche : spécification produit, architecture système, schéma, contrat d'API, conception du SDK, modèle de sécurité, roadmap.
- Décisions : un monolithe modulaire avec un worker Celery ; PostgreSQL avec la RLS comme seconde couche d'isolation des tenants ; chiffrement par enveloppe des payloads de trace, avec une clé par tenant ; identifiants de trace/span fournis par le client, identifiants de ligne générés par le serveur et ingestion idempotente ; une seule table de spans pour tous les types d'opération (identifiants compatibles OTel) ; évaluations déterministes et évaluations par modèle stockées et affichées séparément. Justification et alternatives dans `architecture.md` §8.
- Environnement constaté : Python 3.12.5 / 3.13.7, Docker 28, Node 20.18, npm 11. Ni `uv` ni Postgres/Redis ne sont installés en local ; Postgres et Redis tourneront dans Docker.
- Revue : trois relecteurs de conception indépendants (sécurité, cohérence, couverture des exigences) ont produit 77 constats bruts, dont 9 critiques (6 distincts après dédoublonnage). La documentation les résout désormais tous ; voir `reviews/phase-1-architecture-review.md`. Principaux changements : un rôle de base dédié à l'authentification pour les recherches faites avant qu'un tenant soit connu, un parcours d'invitation, des identifiants de ligne générés par le serveur, un contrat d'ingestion complet (résultat par élément, règles de fusion, totaux recalculés), un AEAD lié à la ligne avec des sous-clés HKDF, et une liste d'extensions qui réduit le périmètre.
- Tests exécutés : aucun, cette phase n'a produit que de la documentation.
- Limites connues : aucune implémentation n'a encore validé la conception. Le README liste les décisions ouvertes.
- Commits : 1c0e29f, 00cf37e, e3c8c2e, 1736d04, ad380c9, bf2469f.

## 2026-12-03, documentation bilingue et style

- Tâche : passer toute la documentation au style humanisé, sans aucun double tiret ni tiret long, et faire du français la langue principale.
- Décisions : la version française est à la racine (`README.md`, `docs/`) et la version anglaise est dans `README.en.md` et `docs/en/`. Les tableaux Markdown utilisent un seul tiret par cellule de séparation, les commentaires des blocs SQL utilisent `#` et les flèches Mermaid utilisent `==>`.
- Vérifications : aucun double tiret ni tiret long trouvé ; tous les liens et ancres internes résolus ; parité FR/EN contrôlée par script (code en ligne, nombres, lignes de tableaux, lignes de code identiques).
- Commits : ab8cb93 (anglais), puis le commit qui ajoute ce journal.

## 2026-12-04, phase 2 (partie 1) : fondations du backend

- Tâche : outillage Python, cœur de l'application, base de données avec RLS, primitives de sécurité, moteur de masquage, journalisation structurée.
- Décisions :
  - `uv` installé via Homebrew ; Python 3.12 épinglé ; ruff, mypy strict, pytest.
  - Le rôle `agentops_migrator` contourne la RLS (tâches d'exploitation, préparation des tests). Les docs sont mises à jour.
  - Le pool exécute `RESET ALL` au retour d'une connexion, après un rollback, et le valide. `DISCARD ALL` aurait cassé le cache de requêtes préparées d'asyncpg.
  - Redis n'est pas encore dans la stack de dev : il arrivera avec la limitation de débit.
  - Les journaux de httpx et httpcore passent en WARNING, car ils écrivent les URL complètes avec leur query string.
- Revue adverse : un relecteur par module a cherché des défauts en les prouvant par du code exécuté. Primitives : 4 constats mineurs (sémaphore lié à une seule boucle asyncio, hash non ASCII qui levait une exception, mot de passe non encodable accepté par la politique, version hors plage). Masquage : 3 constats majeurs (détection des cartes super linéaire, noms de champs secrets non classés, gros JSON analysé comme du texte) et 4 mineurs. Tous corrigés avec un test de non-régression.
- Bugs trouvés par les tests : un réglage posé au niveau de la session survivait au retour dans le pool (le rollback du pool annulait le `RESET ALL`) ; une erreur de lecture du corps était transformée en 400 par FastAPI au lieu de 413 ; httpx journalisait les query strings.
- Tests exécutés : 314 tests, tous verts (dont les tests RLS contre Postgres 16), couverture des branches de 92 %, ruff et mypy strict sans erreur.
- Commits : 3de82c7, 51ea1cb, 0418064, ca73087, 13ae2c7, 17b421e, 25f75ae, e165c58, 3a8fdc3, 564d633, 62c10f5.
- Limites connues : le formatage n'est pas vérifié automatiquement (la commande de vérification de ruff demande une option à double tiret) ; les migrations n'apparaissent pas dans la couverture car Alembic les charge hors du traceur ; le masquage d'une chaîne pathologique d'1 Mio prend environ 1,3 s.

## 2026-12-04, phase 2 (partie 2) : authentification et clés d'API

- Tâche : étape 6 de la feuille de route, le module d'auth (inscription, connexion, rafraîchissement, déconnexion, déconnexion globale, changement de mot de passe, changement de tenant, `/auth/me`), les endpoints `/api-keys` et l'authentification par clé d'API, la limitation de débit Redis, le cache des principals et les événements d'audit. Jalons de sécurité 1 et 2.
- Décisions :
  - Redis entre dans la stack de dev : `redis:7.4-alpine`, mot de passe tiré de `AGENTOPS_REDIS_PASSWORD` dans `deploy/dev/.env`, configuration passée sur stdin pour que le mot de passe n'apparaisse pas dans la liste des processus, `FLUSHALL`, `FLUSHDB`, `CONFIG` et `DEBUG` désactivées, exécution sous l'utilisateur `redis`, écoute sur `127.0.0.1:6379`. Les tests nettoient leurs propres clés par préfixe.
  - Nouveaux paramètres : `AGENTOPS_JWT_SECRET` (au moins 32 octets), `AGENTOPS_API_KEY_PEPPERS` (un objet JSON qui associe une version à un pepper, chacun d'au moins 32 octets, versions de 1 à 32767, la plus haute signe les nouvelles clés) et `AGENTOPS_REDIS_URL`. Les valeurs refusées n'apparaissent jamais dans les messages d'erreur.
  - Le rôle auth reçoit aussi `INSERT (id, name, slug)` et `SELECT (name, slug)` sur `tenants`, car l'inscription crée le tenant avant qu'un tenant soit défini et `/auth/me` liste le nom des memberships. `refresh_tokens` a une RLS forcée sans politique, donc seul le rôle auth la lit.
  - L'accès aux données passe par des tables SQLAlchemy Core avec des listes de colonnes explicites, car les droits par colonne (`users.password_hash`, `api_keys.secret_hash`) cassent les selects d'entités ORM.
  - Login (facultatif) et switch-tenant sont les seuls endpoints qui prennent un `tenant_id`, et seulement pour choisir parmi les memberships de l'appelant.
  - Le rafraîchissement et chaque révocation verrouillent la ligne de l'utilisateur avant de toucher aux jetons de rafraîchissement. L'écriture finale de la connexion ne réussit que si `token_version` n'a pas changé pendant le calcul Argon2.
  - La limitation de débit utilise une fenêtre glissante dans Redis avec un seul script Lua atomique. Les compartiments d'auth échouent en mode fermé, ceux d'avant authentification et par principal en mode ouvert. Les clients IPv6 sont regroupés par /64, et les clés Redis contiennent le SHA-256 de l'email normalisé, jamais l'email.
  - Le cache des principals garde `(token_version, role)` pendant 5 s, met aussi en cache un résultat négatif, et lit la base quand Redis est indisponible.
  - Une connexion échouée est auditée sous `auth.login.failed` avec un tenant NULL et une raison, jamais avec l'email.
  - Les docs sont mises à jour (contrat d'API, schéma, modèle de sécurité).
- Revue adverse : quatre relecteurs ont travaillé en parallèle sur des bases de test isolées, chacun sous un angle (cycle de vie des sessions et des jetons, privilèges de base de données et isolation, résistance aux abus, clés d'API et autorisation), et ont prouvé chaque constat par un test exécuté. 13 constats confirmés, 8 problèmes distincts, aucun critique. Majeurs : un rafraîchissement en cours survivait aux révocations ; la détection de réutilisation ratait un jeton qui tournait au même moment ; les compartiments par IP utilisaient l'adresse IPv6 complète. Mineurs : connexion avec l'ancien mot de passe pendant un changement de mot de passe, caractères de contrôle qui donnaient 500, curseurs falsifiés et dates hors limites qui donnaient 500, connexion refusée qui consommait les autres compartiments, clé d'API acceptée sur les routes `/auth`. Chaque correctif est venu avec un test de non-régression qui échouait sur l'ancien code. Un dernier relecteur a confirmé les correctifs et trouvé deux autres problèmes mineurs, tous deux corrigés. Voir `reviews/phase-2-security-review.md`. Les jalons 1 et 2 sont validés.
- Tests exécutés : 479 tests, tous verts, couverture des branches de 93 %, ruff, ruff format check et mypy strict sans erreur.
- Commits : 8c32eb6, 3048dd2, 752346e, 917434a.
- Limites connues : un seul Argon2 à la fois par processus par défaut (environ 20 connexions par seconde avant 503) ; dans une course étroite, le cache des principals peut accepter un ancien jeton d'accès jusqu'à 5 s après une déconnexion globale ; une connexion qui chevauche une déconnexion globale reçoit un 401 ; la révocation des sessions d'un membre retiré et les invitations arrivent avec l'étape 7 ; CORS n'est pas encore configuré ; le `.env` de dev ne contient que les mots de passe de la base et de Redis, donc lancer l'API en local demande encore le secret JWT et les peppers.

## 2026-12-05, phase 2 (partie 3) : tenants

- Tâche : étape 7 de la feuille de route, les endpoints `/tenant` (paramètres, membres, transfert de propriété, suppression), les endpoints `/invitations` y compris l'acceptation, `GET /audit-logs` et les tests d'isolation. Jalon de sécurité 4.
- Décisions :
  - La migration 0003 ajoute `invitations` avec `accepted_by`, `UNIQUE (tenant_id, id)`, un index sur `(tenant_id, created_at DESC, id DESC)` et une RLS forcée. Le rôle app lit toutes les colonnes sauf `token_hash`, insère, et ne met à jour que `revoked_at` ; le rôle auth lit et met à jour `accepted_at` et `accepted_by`. Le rôle app reçoit aussi `UPDATE (role)` et `DELETE` sur `memberships` et `UPDATE (deleted_at)` sur `tenants`. Le rôle app ne crée toujours aucun membership : le rôle auth les crée, à l'inscription ou quand une invitation est acceptée.
  - `api_keys.creator_removed_at` est renseigné quand le créateur de la clé est retiré, et `GET /api-keys` l'affiche.
  - Le rôle actuel de la cible et le nouveau rôle doivent être ≤ au rôle de l'appelant : seuls les owners modifient ou retirent une ligne owner, ou donnent le rôle owner. Le dernier owner ne peut être ni rétrogradé ni retiré (409 `last_owner`).
  - Chaque changement de membership, transfert de propriété, modification des paramètres, suppression du tenant et création d'invitation verrouille la ligne du tenant (`FOR NO KEY UPDATE`) et relit le rôle de l'appelant sous ce verrou.
  - Retirer un membre supprime le membership, signale les clés d'API qu'il a créées, révoque ses invitations en attente et ses jetons de rafraîchissement pour le tenant, sous le même verrou sur la ligne de l'utilisateur que le rafraîchissement. Rétrograder un membre révoque ses invitations en attente dont le rôle dépasse le nouveau rôle.
  - `PATCH /tenant` utilise des types stricts, refuse les champs inconnus et les valeurs null, remplace `redaction_config` et `quotas` en entier, et n'écrit et n'audite que les champs dont la valeur change. `allowed_providers` et les quotas exigent owner. La liste des fournisseurs est une constante jusqu'à la Phase 3.
  - `DELETE /tenant` renseigne `deleted_at`, révoque tous les jetons de rafraîchissement du tenant et marque comme périmées les entrées de cache des membres. La tâche de purge et le crypto-effacement arrivent avec le worker.
  - L'acceptation d'une invitation répond le même 404 `invitation_invalid` dans tous les cas invalides et ne change pas de tenant. La création d'invitation est limitée à 100 par heure par tenant et l'acceptation à 10 par 15 min par utilisateur, les deux en mode fermé.
  - L'invalidation du cache des principals écrit un marqueur `stale` pendant 5 s au lieu de supprimer l'entrée, et le remplissage utilise `SET NX`.
  - Les champs texte refusent les contrôles C0 et C1, les séparateurs de ligne et de paragraphe et les surcharges bidi.
  - `auth.tenant.switched` n'enregistre plus l'id du tenant précédent.
  - Le test de permissions des routes fige `(min_role, scope)` pour chaque route, et les routes WebSocket et les montages échouent en mode fermé.
  - Les docs sont mises à jour (contrat d'API, schéma, modèle de sécurité).
- Revue adverse : quatre relecteurs ont travaillé en parallèle sur des bases de test isolées, chacun sous un angle (autorisation, invitations, isolation et privilèges, paramètres et abus), et ont prouvé chaque constat par un test exécuté. 8 constats confirmés, 7 problèmes distincts, aucun critique. Majeurs : une invitation en attente survivait à la rétrogradation ou au retrait de son invitant ; une requête en cours pouvait remettre en cache un membership retiré jusqu'à 5 s ; la suppression du tenant et la modification des paramètres se fiaient au rôle lu avant le verrou. Mineurs : le test de permissions des routes ne voyait pas les routes WebSocket ni les montages, `auth.tenant.switched` montrait l'id du tenant précédent, `retention_days: true` était stocké sous la forme 1, les champs texte acceptaient les contrôles C1, les surcharges bidi et les séparateurs de ligne. Chaque correctif est venu avec un test de non-régression qui échouait sur l'ancien code. Un dernier relecteur a désactivé chaque correctif sur une copie de travail, vu son test échouer, et trouvé deux autres problèmes mineurs, tous deux corrigés. Voir `reviews/phase-2-security-review.md`. Le jalon 4 est validé.
- Tests exécutés : 616 tests, tous verts, couverture des branches de 93 %, ruff, ruff format check et mypy strict sans erreur.
- Commits : 0dc9da3, 5d002f8.
- Limites connues : une lecture du cache en cours plus longtemps que les 5 s du marqueur peut encore réécrire l'ancien état ; la déconnexion globale et le changement de mot de passe ne marquent que les clés de cache qui existent au moment où ils s'exécutent ; une invitation acceptée juste avant le retrait de son invitant garde son rôle ; la suppression d'un tenant ne fait que marquer le tenant jusqu'à l'arrivée du worker et de `tenant_data_keys` ; la liste des fournisseurs est une constante du code jusqu'à la Phase 3.
