# AgentOps

English version: [README.en.md](README.en.md)

AgentOps est une plateforme d'observabilité, d'évaluation et de fiabilité pour agents IA. Elle enregistre les traces de chaque appel LLM et de chaque appel d'outil, suit les tokens et les coûts, analyse les échecs, lance des évaluations et déclenche des alertes. Un SDK Python instrumente vos propres agents.

## État

La phase 1 (architecture) est approuvée. La phase 2 (fondations du backend) est terminée, en attente du point de contrôle de fin de phase. La phase 3 (observabilité et moteur d'exécution) est terminée, et l'utilisateur a approuvé son point de contrôle le 2026-12-20 : les prix des modèles, la recherche de coût, l'analytique, les fournisseurs LLM, le worker Celery avec la tâche de nettoyage des exécutions abandonnées et le moteur d'exécution (les définitions de workflows, puis les lancements avec leurs quotas et leurs tâches de nettoyage) sont faits, et le jalon de sécurité 5 est validé. La phase 4, le SDK Python, est terminée, en attente du point de contrôle de fin de phase : le cœur du SDK (étape 1), le transport qui envoie les données (étape 2) et les tests d'intégration contre un vrai serveur backend (étape 3) sont faits, et la revue de sécurité de la phase 4 est close. Cette section ne liste que ce qui est implémenté et validé, et elle est mise à jour à la fin de chaque phase.

| Domaine | État |
| - | - |
| Architecture et documents de conception | Approuvés (revue de conception sous 3 angles, 77 constats résolus) |
| Backend : outillage, cœur, base de données avec RLS, primitives de sécurité, masquage, journalisation | Implémenté et testé (314 tests, 92 % de couverture) |
| Backend : authentification et clés d'API | Implémenté et testé (479 tests, 93 % de couverture) |
| Backend : tenants (membres, invitations, paramètres, journaux d'audit, RBAC) | Implémenté et testé (616 tests, 93 % de couverture) |
| Backend : agents | Implémenté et testé (725 tests, 93 % de couverture) |
| Backend : exécutions, ingestion et chiffrement des traces | Implémenté et testé (918 tests, 94 % de couverture) |
| Backend : prix des modèles et recherche de coût | Implémenté et testé (978 tests, 94 % de couverture) |
| Backend : analytique | Implémenté et testé (1015 tests, 94 % de couverture) |
| Backend : fournisseurs LLM (mock, compatible OpenAI, Anthropic) | Implémenté et testé (1244 tests, 95 % de couverture) |
| Backend : worker Celery, beat et nettoyage des exécutions abandonnées | Implémenté et testé (1271 tests, 95 % de couverture) |
| Backend : définitions de workflows du moteur d'exécution (étape 5a) | Implémenté et testé (1442 tests, 95 % de couverture) |
| Backend : lancements de workflows, runner, quotas et nettoyage du moteur d'exécution (étape 5b) | Implémenté et testé (1544 tests, 95 % de couverture) |
| SDK : cœur (traces, spans, `llm_call`, `log_event`, sérialisation, masquage côté client), phase 4 étape 1 | Implémenté et testé (158 tests SDK, 99 % de couverture ; 101 tests de contrat côté backend, 1645 tests backend au total) |
| SDK : transport (thread, lots, nouvelles tentatives, `flush`, `shutdown`, `atexit`, compatibilité avec fork), phase 4 étape 2 | Implémenté et testé (248 tests SDK, 99 % de couverture ; 102 tests de contrat côté backend, 1646 tests backend au total) |
| SDK : tests d'intégration contre un vrai serveur uvicorn, phase 4 étape 3 | Implémenté et testé (4 tests d'intégration ; 106 tests de contrat côté backend, 1650 tests backend au total) |
| Frontend, infra | Non démarré |

## Documentation

- [Architecture et spécification produit](docs/architecture.md)
- [Schéma de base de données](docs/database-schema.md)
- [Contrat d'API](docs/api-contract.md)
- [Conception du SDK Python](docs/sdk-design.md)
- [Sécurité et modèle de menaces](docs/security-model.md)
- [Revue d'architecture de la phase 1](docs/reviews/phase-1-architecture-review.md)
- [Revue de sécurité de la phase 2](docs/reviews/phase-2-security-review.md)
- [Revue de sécurité de la phase 3](docs/reviews/phase-3-security-review.md)
- [Revue de sécurité de la phase 4](docs/reviews/phase-4-security-review.md)
- [Feuille de route](docs/roadmap.md)
- [Journal de développement](docs/DEVLOG.md)

## Décisions ouvertes

Ces options par défaut ont été approuvées avec la phase 1 :

1. Outillage Python : `uv`, avec un lockfile épinglé par hash, installé avec `brew install uv`.
2. File de tâches : Celery, avec un pont `asyncio.run` pour chaque tâche. L'alternative, arq, est en mode maintenance.
3. Délai d'expiration des exécutions SDK inactives : 30 minutes sans nouveau span → FAILED (`abandoned`).
4. Notifications v1 : dans l'application uniquement. Les webhooks font partie des extensions.
5. Limite du périmètre : la [liste des extensions](docs/roadmap.md#extensions-uniquement-après-validation-du-parcours-final) n'est construite qu'après validation du parcours final de bout en bout.
6. Rétention par défaut : 30 jours par tenant, configurable de 1 à 3650.

## Stack prévue

- Backend : Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), PostgreSQL 16, Redis 7, Celery, Alembic, pytest.
- Frontend : React, TypeScript, Vite, Tailwind CSS, Recharts.
- Infra : Docker Compose, Caddy (TLS), logs JSON structurés, un modèle de traces compatible OpenTelemetry.
