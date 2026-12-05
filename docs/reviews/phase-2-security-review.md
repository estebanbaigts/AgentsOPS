# Phase 2 : revue de sécurité

Ce document couvre les jalons de sécurité atteints pendant la Phase 2. Les jalons 1, 2 et 4 sont revus ci-dessous. Le jalon 3 sera ajouté ici avec l'étape exécutions.

## Jalons 1 et 2 : authentification et clés d'API

Date : 2026-12-04

### Périmètre

Étape 6 de la feuille de route : inscription, connexion, rafraîchissement, déconnexion, déconnexion globale, changement de mot de passe, changement de tenant, `/auth/me`, les endpoints `/api-keys`, l'authentification par clé d'API, la limitation de débit Redis, le cache des principals, les événements d'audit et les tables d'identité avec leurs droits. Commits 8c32eb6, 3048dd2, 752346e et 917434a.

### Méthode

Quatre relecteurs ont travaillé en parallèle, chacun sur sa propre base de test isolée et sous un seul angle : cycle de vie des sessions et des jetons, privilèges de base de données et isolation, résistance aux abus, clés d'API et autorisation. Un constat ne comptait que si un test exécuté le prouvait. Les relecteurs ont confirmé 13 constats, qui se ramènent à 8 problèmes distincts. Aucun n'est critique.

Avant chaque correctif, le correcteur a écrit un test de non-régression et l'a vu échouer sur l'ancien code. Un dernier relecteur a ensuite vérifié les correctifs. Pour le verrou sur la ligne de l'utilisateur, il a désactivé le verrou et vu les tests de concurrence échouer. Il a aussi trouvé deux nouveaux problèmes mineurs, tous deux corrigés (les deux dernières lignes du tableau).

### Constats

| Gravité | Problème | Correctif | Test de non-régression |
| - | - | - | - |
| Majeur | Un rafraîchissement déjà en cours survivait à logout-all, change-password, logout et switch-tenant, et laissait un jeton de rafraîchissement valide. Deux relecteurs l'ont signalé. | Le rafraîchissement et chaque révocation verrouillent la ligne de l'utilisateur (`SELECT ... FOR NO KEY UPDATE`) avant de toucher aux jetons de rafraîchissement. | Mettre en pause un rafraîchissement après sa prise de verrou, exécuter chaque révocation, puis vérifier que le jeton émis par ce rafraîchissement reçoit un 401. |
| Majeur | La détection de réutilisation ratait un jeton qui tournait au même moment. | Le même verrou sur la ligne de l'utilisateur. | Après la période de grâce, rejouer un ancien jeton pendant que son successeur tourne, et vérifier que toute la famille finit révoquée. |
| Majeur | Les compartiments par IP utilisaient l'adresse IPv6 complète, si bien qu'un client disposant d'un /64 obtenait autant de nouveaux compartiments qu'il voulait. | Les clients IPv6 sont regroupés par /64, et les adresses IPv4 mappées sont traitées comme de l'IPv4. | Envoyer des requêtes depuis de nombreuses adresses d'un même /64 et vérifier qu'elles partagent un compartiment. |
| Mineur | Une connexion avec l'ancien mot de passe pouvait encore réussir pendant le changement de mot de passe. | L'écriture finale de la connexion ne réussit que si `token_version` n'a pas changé pendant le calcul Argon2. | Changer le mot de passe pendant qu'une connexion avec l'ancien mot de passe le vérifie, et vérifier que la connexion échoue. |
| Mineur | Un caractère NUL ou un autre caractère de contrôle dans les champs d'inscription, de connexion ou de nom de clé d'API atteignait Postgres et renvoyait 500. | Refusé à la validation avec un 422. | Envoyer chaque champ avec un caractère de contrôle et attendre un 422. |
| Mineur | Certains curseurs de pagination falsifiés, et un `expires_at` au-delà de l'an 9999 une fois converti en UTC, renvoyaient 500. | Les deux renvoient 422. | Envoyer chaque curseur malformé et la date hors limites, et attendre un 422. |
| Mineur | Une connexion refusée par un compartiment consommait quand même les autres compartiments de la victime. | Un seul script Lua vérifie les trois compartiments de connexion et enregistre la tentative dans tous ou dans aucun. | Remplir un compartiment, envoyer d'autres tentatives, et vérifier que les autres compartiments n'ont pas bougé. |
| Mineur | Register, login et refresh acceptaient une clé d'API `aok_` comme bearer. | Toutes les routes `/auth` répondent 403 à un bearer `aok_`. | Appeler chaque route `/auth` avec une clé d'API et attendre un 403. |
| Mineur (dernière revue) | Des connexions simultanées d'un utilisateur dont le hash devait être recalculé recevaient un 401. | La garde de la connexion ne vérifie plus que `token_version`. | Lancer deux connexions en même temps pour un utilisateur dont le hash est obsolète, et vérifier que les deux réussissent. |
| Mineur (dernière revue) | Le verrou de switch-tenant n'avait pas de test de non-régression. | Test ajouté. | Lancer switch-tenant pendant un rafraîchissement en cours et vérifier que le jeton émis par ce rafraîchissement reçoit un 401. |

### Verdict

Le jalon 1 (authentification terminée) et le jalon 2 (introduction des clés d'API) sont validés : aucun constat critique, et aucun constat majeur encore ouvert.

Tests à la fin de l'étape : 479 réussis, 93 % de couverture des branches, ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- Par défaut, le hachage des mots de passe exécute un seul Argon2 à la fois par processus (`configure_hashing_concurrency` n'est pas encore relié à un paramètre). Un processus traite donc environ 20 connexions par seconde avant de répondre 503. Ce réglage se fera au déploiement (Phase 7).
- Cache des principals : une requête qui a lu la base juste avant le commit d'une déconnexion globale peut réécrire l'ancien état après l'invalidation. L'ancien jeton d'accès peut alors fonctionner jusqu'à 5 s. La conception l'accepte, puisque le cache ne dure que quelques secondes.
- Un préfixe de clé d'API inconnu est refusé un peu plus vite qu'un préfixe connu avec un mauvais secret. L'espace des préfixes est de 36^8 et le secret fait 256 bits, donc cet écart de temps n'aide pas à deviner une clé.
- Une connexion correcte qui chevauche une déconnexion globale du même utilisateur reçoit un 401 et doit être relancée.
- L'inscription révèle toujours si un email a un compte (409), comme déjà documenté.
- La révocation des familles de jetons d'un membre retiré, le signalement de ses clés d'API et les invitations arrivent avec l'étape tenants (étape 7), en même temps que les endpoints des membres (fait à l'étape 7, voir le jalon 4).
- CORS n'est pas encore configuré (phase frontend), et la défense CSRF de `/auth/refresh` en dépend.
- Le `.env` de dev ne contient que les mots de passe de la base et de Redis. Les tests génèrent leur propre secret JWT et leurs propres peppers : lancer l'API en local demande donc ces paramètres, qui arriveront avec la configuration d'exécution.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalon 4 : multi-tenant

Date : 2026-12-05

### Périmètre

Étape 7 de la feuille de route : les endpoints `/tenant` (paramètres, membres, transfert de propriété, suppression), les endpoints `/invitations` y compris l'acceptation, `GET /audit-logs`, la migration 0003 (la table `invitations`, `api_keys.creator_removed_at`, et les nouveaux droits sur `memberships` et `tenants`), l'invalidation du cache des principals et les tests de permissions des routes. Commits 0dc9da3 et 5d002f8.

### Méthode

Quatre relecteurs ont travaillé en parallèle, chacun sur sa propre base de test isolée et sous un seul angle : autorisation, invitations, isolation et privilèges, paramètres et abus. Un constat ne comptait que si un test exécuté le prouvait. Les relecteurs ont confirmé 8 constats, qui se ramènent à 7 problèmes distincts. Aucun n'est critique.

Avant chaque correctif, le correcteur a écrit un test de non-régression et l'a vu échouer sur l'ancien code. Un dernier relecteur a ensuite désactivé chaque correctif sur une copie de travail et vu son test échouer. Il a aussi trouvé deux nouveaux problèmes mineurs, tous deux corrigés (les deux dernières lignes du tableau).

Les tests d'isolation créent deux tenants entièrement peuplés. Avec le jeton de l'owner du tenant A et la clé d'API `read` de A, chaque endpoint qui prend un id reçoit un 404 pour les id de B, chaque liste ne renvoie que les lignes de A, et `GET /tenant` renvoie A. Un utilisateur de A qui accepte un jeton d'invitation de B émis pour un autre email reçoit un 404, et les détails d'audit ne nomment jamais un autre tenant. Une garde de schéma interroge `pg_catalog` : chaque table publique qui a une colonne `tenant_id`, ainsi que `tenants`, a la RLS activée et forcée et une politique pour `agentops_app`. `refresh_tokens` est la seule exception documentée (RLS forcée, sans politique).

### Constats

| Gravité | Problème | Correctif | Test de non-régression |
| - | - | - | - |
| Majeur | Une invitation en attente survivait à la rétrogradation ou au retrait de l'admin qui l'avait créée : cet admin pouvait récupérer une place d'admin via une adresse qu'il contrôle. Deux relecteurs l'ont signalé. | Retirer un membre révoque ses invitations en attente, et le rétrograder révoque celles dont le rôle dépasse le nouveau rôle. La création d'invitation relit le rôle de l'appelant sous le verrou de la ligne du tenant. | Retirer l'invitant, ou le rétrograder sous le rôle de l'invitation, et vérifier que ses invitations en attente finissent révoquées. Retirer un admin pendant que sa requête d'invitation attend le verrou du tenant, et attendre un 403. |
| Majeur | Une requête en cours au moment du retrait d'un membre ou de la suppression du tenant pouvait réécrire l'ancien membership dans le cache des principals : le jeton d'accès du membre retiré fonctionnait encore jusqu'à 5 s. | L'invalidation écrit un marqueur `stale` pendant 5 s au lieu de supprimer l'entrée, le remplissage utilise `SET NX`, et une lecture qui trouve le marqueur lit la base sans mettre en cache. | Mettre en pause une lecture de principal après sa lecture en base, retirer ou rétrograder le membre ou supprimer le tenant, laisser la lecture se terminer, puis vérifier que l'ancien jeton d'accès reçoit un 401 (un 403 après une rétrogradation). |
| Majeur | La suppression du tenant et la modification des paramètres se fiaient au rôle lu avant le verrou : un owner retiré ou rétrogradé pendant l'attente de la requête pouvait encore supprimer le tenant ou modifier les paramètres réservés aux owners. | Chaque changement de membership, transfert de propriété, modification des paramètres, suppression du tenant et création d'invitation relit le rôle de l'appelant sous le verrou de la ligne du tenant. | Tenir le verrou de la ligne du tenant, mettre en file le retrait ou la rétrogradation de l'appelant puis sa suppression ou sa modification des paramètres, relâcher le verrou, et attendre un 403 sans aucun effet appliqué. |
| Mineur | Le test de permissions des routes ne voyait pas les routes WebSocket ni les sous-applications montées. | Elles échouent en mode fermé : le test échoue sauf si elles sont dans la liste publique. | Ajouter une route WebSocket et un montage à l'application, et vérifier que le test signale les deux. |
| Mineur | `auth.tenant.switched` montrait l'id du tenant précédent aux admins du tenant cible. | L'événement n'enregistre plus le tenant précédent. | Changer de tenant, lire `/audit-logs` en tant qu'admin du tenant cible, et vérifier que l'id du tenant précédent n'apparaît nulle part. |
| Mineur | Une conversion de types laxiste stockait `retention_days: true` sous la forme 1. | Types stricts : `true` ou `"5"` pour un entier et `"yes"` pour un booléen reçoivent un 422. | Envoyer chaque valeur convertie et attendre un 422, avec le tenant inchangé. |
| Mineur | Les champs texte acceptaient les contrôles C1, les surcharges bidi et les séparateurs de ligne. | Les noms, les emails, les clés de masquage et le filtre `action` des journaux d'audit refusent les contrôles C0 et C1, les séparateurs de ligne et de paragraphe et les surcharges bidi. | Envoyer chaque champ avec chaque classe de caractères et attendre un 422. |
| Mineur (dernière revue) | La déconnexion globale et le changement de mot de passe supprimaient le marqueur `stale` au lieu de l'écrire. | Ils écrivent eux aussi le marqueur. | Retirer un membre, lancer logout-all depuis sa session dans un autre tenant pendant qu'une lecture est en cours, et vérifier que le jeton du membre retiré reçoit un 401. |
| Mineur (dernière revue) | Un test de concurrence ne couvrait pas le correctif du cache. | Assertion ajoutée. | Le test de concurrence échoue désormais quand le correctif du cache est désactivé. |

### Verdict

Le jalon 4 (activation du multi-tenant) est validé : aucun constat critique, et aucun constat majeur encore ouvert.

Tests à la fin de l'étape : 616 réussis, 93 % de couverture des branches, ruff, ruff format check et mypy strict sans erreur.

### Risques résiduels

- Une lecture du cache des principals qui reste en cours plus longtemps que les 5 s du marqueur `stale` peut encore réécrire l'ancien état.
- La déconnexion globale et le changement de mot de passe ne marquent que les clés de cache qui existent au moment où ils s'exécutent. Une lecture en cours pour un tenant qui n'a pas encore de clé peut mettre en cache l'ancien `token_version` jusqu'à 5 s, ce qui reste dans les quelques secondes que le cache tolère déjà.
- Une invitation acceptée juste avant le retrait de son invitant garde son rôle, car l'acceptation a été validée en premier.
- La suppression d'un tenant ne fait que marquer le tenant et révoquer ses sessions. La tâche de purge et le crypto-effacement arrivent avec le worker et `tenant_data_keys`.
- La liste des fournisseurs est une constante du code jusqu'à ce que la Phase 3 déplace les fournisseurs dans la configuration.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalon 3

Le jalon 3 (persistance des traces d'exécution) est revu avec l'étape exécutions, et ses résultats seront ajoutés à ce document.
