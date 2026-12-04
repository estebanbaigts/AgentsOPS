# AgentOps backend

Service FastAPI d'AgentOps. La conception est décrite dans la [documentation](../docs/architecture.md) ([English](../docs/en/architecture.md)).

The FastAPI service of AgentOps. The design is described in the [English documentation](../docs/en/architecture.md).

## Démarrage local / Local setup

1. Copier `deploy/dev/.env.example` vers `deploy/dev/.env` et remplacer chaque mot de passe. / Copy `deploy/dev/.env.example` to `deploy/dev/.env` and replace every password.
2. Lancer Postgres / Start Postgres: `docker compose -f deploy/dev/compose.yaml up -d` (depuis la racine du dépôt / from the repository root).
3. Depuis `backend/` / From `backend/`: `make install`, `make migrate`, `make test`.

Les tests de base de données utilisent la base `agentops_test` et lisent les mots de passe dans `deploy/dev/.env`. / Database tests use the `agentops_test` database and read the passwords from `deploy/dev/.env`.

## Commandes / Commands

| Objectif / Goal | Commande / Command |
| - | - |
| Installer les dépendances (dev inclus) / Install dependencies (dev included) | `make install` |
| Lint | `make lint` |
| Formater / Format | `make fmt` |
| Vérification des types / Type check | `make typecheck` |
| Tests | `make test` |
| Couverture / Coverage | `make cov` |
| Toutes les vérifications / All checks | `make check` |
| Migrations de la base de dev / Dev database migrations | `make migrate` |
