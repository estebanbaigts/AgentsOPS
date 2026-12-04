# Phase 2 : revue de sécurité

Ce document couvre les jalons de sécurité atteints pendant la Phase 2. Les jalons 1 et 2 sont revus ci-dessous. Les jalons 3 et 4 seront ajoutés ici plus tard dans la Phase 2.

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
- La révocation des familles de jetons d'un membre retiré, le signalement de ses clés d'API et les invitations arrivent avec l'étape tenants (étape 7), en même temps que les endpoints des membres.
- CORS n'est pas encore configuré (phase frontend), et la défense CSRF de `/auth/refresh` en dépend.
- Le `.env` de dev ne contient que les mots de passe de la base et de Redis. Les tests génèrent leur propre secret JWT et leurs propres peppers : lancer l'API en local demande donc ces paramètres, qui arriveront avec la configuration d'exécution.

La liste complète se trouve dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).

## Jalons 3 et 4

Le jalon 3 (persistance des traces d'exécution) et le jalon 4 (activation du multi-tenant) seront revus plus tard dans la Phase 2, avec les étapes tenants et exécutions. Leurs résultats seront ajoutés à ce document.
