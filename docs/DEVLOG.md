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
