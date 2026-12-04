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
