# Phase 1 : revue d'architecture

Date : 2026-12-03

Méthode : trois relecteurs indépendants ont chacun lu tous les documents de conception sous un seul angle (sécurité, cohérence interne ou couverture des exigences). Ils ont relevé 77 constats bruts (9 critiques, 44 majeurs, 24 mineurs). Après fusion des doublons signalés par plusieurs relecteurs, il restait 6 problèmes critiques distincts. Chaque constat a été résolu dans la documentation, soit par un changement de conception, soit par une entrée explicite dans les extensions ou les limites connues. Aucun code n'existait au moment de la revue : elle porte uniquement sur la conception et ne valide aucune implémentation.

## Constats critiques

| Constat | Résolution |
| - | - |
| La RLS rendait impossibles les recherches avant tenant (clé d'API par préfixe, jeton de rafraîchissement par hash, appartenances à la connexion) ainsi que les jobs worker inter-tenants, ce qui incitait à un contournement discret | Rôle dédié `agentops_auth` : `BYPASSRLS`, mais avec des droits limités aux tables d'identité. Les jobs du worker listent les ID de tenants par ce rôle, puis exécutent une transaction cloisonnée par tenant. |
| Pré-détournement de compte et énumération via « ajouter un membre par email » | Jetons d'invitation liés à l'email invité et transmis hors bande. Réponse 202 uniforme à l'invitation. |
| Clé primaire d'exécution choisie par le client : oracle d'existence inter-tenants et blocage de l'ingestion | ID de ligne générés par le serveur. Idempotence sur `(tenant_id, trace_id)` et `(tenant_id, execution_id, span_id)`. |
| Aucune transition PENDING → RUNNING définie pour les exécutions SDK, qui ne pouvaient donc jamais se terminer | Les exécutions SDK sont créées à l'état RUNNING. PENDING est réservé au moteur d'exécution (runtime). Table complète des transitions ajoutée. |
| Sémantique d'upsert du début et de la fin d'un span non définie ; les lignes ne contenant que la fin violaient NOT NULL | Règles de fusion par colonne ; `kind` et `name` obligatoires à chaque phase. |
| Totaux dénormalisés comptés deux fois en cas de retry ; les spans de `/ingest` n'avaient aucune référence d'exécution | Totaux recalculés à chaque lot, jamais incrémentés. Les éléments span portent `trace_id` ; l'élément exécution est répété dans chaque lot ; résultats par élément. |

## Constats majeurs (regroupés)

| Thème | Résolution |
| - | - |
| Erreurs du prédicat RLS quand le paramètre n'est pas défini ; tenant perdu après un commit ; insertions d'audit avec un tenant NULL | `NULLIF(current_setting(..., true), '')`, `set_config(..., true)` dans un hook `after_begin`, réinitialisation du pool, politiques d'audit explicites par commande. |
| Tables globales sensibles (`users`, DEK enveloppées, `model_prices`) | Droits par colonne, RLS sur `tenants`, une table `tenant_data_keys` sous RLS, prix en SELECT seul. |
| Rôle périmé dans le JWT, membres retirés qui continuent à rafraîchir leur session, admins pouvant agir sur des owners | Rôle lu à chaque requête ; le rafraîchissement revérifie l'appartenance ; règles rôle ≤ appelant ; seuls les owners modifient les owners. |
| AAD faible, limite de nonces GCM, pas de versionnage des DEK | Sous-clés HKDF par valeur, AAD liée à la ligne, DEK versionnées avec un en-tête de blob. |
| SSRF via webhook (DNS rebinding, adresses IPv6 mappées, variables d'environnement de proxy) | Webhooks déplacés dans les extensions avec la conception complète par IP épinglée. Les notifications v1 sont dans l'application. |
| URL de fournisseurs contrôlées par le tenant ; dépenses fournisseur partagées | Fournisseurs désignés uniquement depuis la configuration serveur ; `allowed_providers` vaut mock par défaut ; quotas par tenant. |
| Calcul Argon2 avant la limitation de débit ; ReDoS via les regex des tenants ; requêtes analytiques coûteuses | Limites par IP avant authentification et exécuteur de hachage borné ; regex des tenants déplacées dans les extensions (re2 quand elles seront ajoutées) ; timeouts de requête, plafonds de plage, limites de concurrence. |
| Troncature avant masquage ; payloads en clair dans les messages Celery ; fuites par les logs | Ordre masquage → troncature → chiffrement ; tâches Celery qui ne portent que des ID ; logs stdlib routés via structlog ; erreurs de validation purgées de l'entrée ; `hide_parameters`. |
| Agents auto-enregistrés avec provider/model NOT NULL ; ligne chaude `last_execution_at` | provider/model nullables avec une colonne `source` ; dernière exécution calculée. |
| `UNIQUE (tenant_id, id)` manquant pour les FK composites ; références de canaux en `uuid[]` ; FK bloquant la suppression des suites | Contraintes ajoutées ; canaux déplacés dans une table de jointure (extension) ; suites archivées. |
| Clés de tri NULL dans la pagination keyset ; sémantique NULL du coût non définie ; filtres sur des colonnes inexistantes | Tri par défaut sur `created_at` ; NULLS LAST avec fenêtres bornées ; sémantique du coût définie ; filtre provider/model via `EXISTS` ; `has_error` = FAILED. |
| Redélivrance Celery, mise en file perdue, time limits dans `asyncio.run`, singletons liés à la boucle | Mise en file après commit, démarrage conditionnel, `asyncio.timeout`, tâches de nettoyage (reapers), engine et clients par tâche. |
| Exécutions bloquées en RUNNING quand le processus SDK meurt | `last_event_at` plus une tâche de nettoyage (reaper) des exécutions abandonnées (FAILED, `abandoned`). |
| Schéma du moteur d'exécution non défini ; source de la sortie attendue non définie ; suites modifiables après des runs | Schéma de workflow v1 et liste d'outils ; métadonnée `expected_from` ; `criteria_snapshot` ; endpoint de tendances. |
| Environnement de démo inaccessible ; aucun déterminisme | CLI opérateur avec un RNG à graine et une ancre temporelle fixe ; bannière de démo. |
| Suppression sécurisée non conçue | `DELETE /tenant`, `DELETE /executions/{id}`, crypto-shredding, une position honnête sur le WAL et les sauvegardes. |
| Ordre de la feuille de route (UI avant les API), pas de test d'acceptation, pas de limite de périmètre | Évaluations, alertes et démo placées avant le frontend ; test e2e du parcours final comme critère d'acceptation ; liste d'extensions. |
| SDK : taille des lots en octets face à la limite de 1 MiB, gestion des 409/413, TLS local face à l'exemple `http://`, clés de tokens masquées par la liste de blocage | Lots bornés en octets et découpage sur 413, gestion des rejets par élément, HTTP limité au loopback, correspondance des clés par segments entiers avec une liste d'autorisation protégée. |

## Constats mineurs

Les constats mineurs portaient sur l'ambiguïté du format des clés d'API (alphabet du préfixe, secret hexadécimal, versionnage du pepper), le verrouillage qu'un utilisateur peut s'infliger lui-même et les déconnexions dues aux courses au rafraîchissement, l'usurpation d'origine via l'ingestion, l'URL de webhook traitée comme un secret, la formulation sur le CSRF, l'amplification d'écriture de `last_used_at`, le propriétaire du span racine, le choix de la clé de partitionnement, l'affirmation sur le crypto-shredding des sauvegardes, l'événement `phase: complete` pour les appels déjà terminés, les écrans d'authentification manquants et la référence aux décisions ouvertes dans le README. Les documents concernés les traitent tous.

## Risques résiduels acceptés
Listés dans [security-model.md § Limites connues et risques résiduels](../security-model.md#limites-connues-et-risques-résiduels).
