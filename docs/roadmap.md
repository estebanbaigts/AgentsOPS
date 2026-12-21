# Feuille de route de développement

Chaque phase se termine par un point de revue qui couvre l'implémentation, la validation, la sécurité, l'état git et l'étape suivante. La phase suivante ne démarre qu'une fois ce point de revue approuvé par l'utilisateur. Les étapes prévues sont des unités de travail et ne fixent pas de nombre cible de commits.

## Phase 1 : architecture (phase en cours)
Docs : [architecture](architecture.md), [schéma de base de données](database-schema.md), [contrat d'API](api-contract.md), [conception du SDK](sdk-design.md), [modèle de sécurité](security-model.md), [revue d'architecture](reviews/phase-1-architecture-review.md), cette feuille de route, [journal de développement](DEVLOG.md).

Jalon : l'utilisateur approuve l'architecture et les décisions ouvertes du [README](../README.md#décisions-ouvertes).

## Phase 2 : socle backend
1. Outillage : pyproject de `backend/` avec uv, ruff, mypy (strict), pytest avec couverture, pre-commit.
2. Cœur : configuration (pydantic-settings, qui rejette les secrets faibles en production), logs JSON structlog avec routage des loggers stdlib, erreurs RFC 7807, app factory, endpoints de santé.
3. Base de données : SQLAlchemy async, Alembic, les trois rôles de base de données, les politiques RLS, une session cloisonnée par tenant (hook `after_begin`), un docker compose de dev pour Postgres et Redis, et des tests RLS (sans tenant, zéro ligne ; un double commit reste cloisonné).
4. Primitives de sécurité, chacune avec ses tests unitaires : argon2id, JWT, rotation des jetons de rafraîchissement, clés d'API, chiffrement par enveloppe avec sous-clés HKDF.
5. Moteur de masquage avec un corpus de tests (cas à masquer et cas à ne pas masquer, secrets coupés à la limite de troncature).
6. Module d'authentification : inscription, connexion, rafraîchissement, déconnexion, changement de mot de passe, limitation des tentatives, événements d'audit. Jalons 1 et 2.
7. Multi-tenant : invitations, membres, dépendance RBAC, test de couverture des permissions par route, test de la matrice des rôles. Jalon 4 : tests inter-tenants pour chaque ressource.
8. Module agents.
9. Exécutions : machine à états, `/ingest` avec résultats par élément et règles de fusion, complétion, annulation, suppression, recalcul des totaux. Jalon 3.

## Phase 3 : observabilité et moteur d'exécution
Arbre de trace, endpoints analytiques avec leurs définitions et leurs tests d'isolation, abstraction des fournisseurs LLM (mock, compatible OpenAI, Anthropic), table de prix et calcul des coûts, worker Celery, moteur d'exécution (runtime) (schéma de workflow v1, timeouts, retries, annulation, quotas), et tâches de nettoyage (reapers) pour les PENDING périmées, les RUNNING abandonnées et les échéances dépassées. Jalon 5.

## Phase 4 : SDK
Le paquet `sdk/` : context managers sync et async, un transport avec batching, backoff, traitement par élément et découpage sur 413, masquage, et appariement des `log_event`. Tests unitaires, plus des tests d'intégration contre un vrai serveur backend (uvicorn en local ; le passage contre l'image docker arrive avec la phase infra).

## Phase 5 : évaluations, alertes et démo (backend)
Évaluateurs (déterministes et basés sur un modèle, tenus séparés), suites, exécutions d'évaluation, résultats, comparaison et tendances. Règles d'alerte évaluées par beat avec transitions conditionnelles, et historique des alertes dans l'application. Un simulateur de démo déterministe, lancé par la commande CLI opérateur `agentops-server demo seed 42` : il crée ou réinitialise un tenant `is_demo`, affiche une seule fois un mot de passe owner généré, et écrit via les mêmes services d'ingestion et du moteur d'exécution, avec `MockProvider`, des ID tirés d'une graine fixe et des horodatages ancrés à minuit UTC.

## Phase 6 : frontend
Vite, React, TypeScript, Tailwind, Recharts et TanStack Query, avec un client typé généré depuis OpenAPI. Écrans : connexion, inscription, changement de tenant, acceptation d'invitation ; Overview ; Agents ; Executions ; Execution Inspector (timeline, arbre de trace, inspecteur d'événements, visualiseur d'E/S, erreurs) ; Traces ; Analytics ; Evaluations ; Alerts ; Settings (membres, invitations, clés d'API avec une boîte de dialogue à copie unique, rétention, masquage, fournisseurs). S'y ajoutent une bannière de démo et des badges d'origine.

## Phase 7 : préparation à la production
Dockerfiles de production (non-root, épinglés), compose avec TLS par Caddy, CI (ruff, mypy, pytest avec services Postgres et Redis, couverture, Bandit, pip-audit, Semgrep, npm audit, typecheck et build du frontend), le job de rétention, un guide de déploiement et une mise à jour du modèle de menaces.

Critère d'acceptation : le test de bout en bout du parcours final passe contre docker compose. Jalon 6, avec un scan de base OWASP ZAP.

## Extensions (uniquement après validation du parcours final)
- Canaux de notification par webhook (garde SSRF par IP épinglée, port 443 uniquement, `trust_env=False`, signatures HMAC horodatées, URL chiffrées).
- Export de traces OTLP/JSON (les ID et attributs sont déjà compatibles OTel).
- Analyse du chemin critique dans la vue de trace.
- Wrappers SDK optionnels pour les clients `openai` et `anthropic`.
- Règles de masquage par regex définies par le tenant (exécutées avec `google-re2`, avec des plafonds sur les motifs et les octets).
- Rollups analytiques et partitionnement mensuel de `spans`.
- Envoi d'emails (vérification, invitations), SSO, et une clé maîtresse adossée à un KMS.
