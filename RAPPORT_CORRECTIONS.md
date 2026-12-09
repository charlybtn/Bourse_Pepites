Rapport des modifications — mémoire prioritaire et réserve
Objectif
Le collecteur conserve désormais deux univers distincts. Un paramètre de lancement manuel permet de reconstruire ces deux files une fois après déploiement, sans effacer le cache SQLite. Il collecte en premier tous les titres ayant passé les préfiltres, puis collecte les titres écartés par les filtres de liquidité, capitalisation ou spread, à titre de réserve.
Phase 1 — Univers prioritaire
Les titres sont ceux qui passent les critères principaux :
actions ordinaires en EUR sur les places prises en charge ;
prix compris entre 1 € et 250 € ;
valeur quotidienne moyenne échangée d'au moins 25 000 € ;
capitalisation d'au moins 20 M€ ;
spread inférieur ou égal à 2 % lorsqu'il est disponible ;
déduplication par ISIN lorsque l'ISIN est fourni.
Les titres avec liquidité ou capitalisation inconnue sont classés en réserve plutôt que perdus. Les titres hors plage de prix ou qui ne sont pas des actions EUR restent exclus.
Le collecteur télécharge les historiques prioritaires en premier. Il ajoute les fondamentaux et les actualités uniquement pour les candidats prioritaires qui passent le score technique, afin de limiter les appels Yahoo.
Phase 2 — Univers secondaire
Une fois que tous les titres prioritaires ont été traités et qu'il ne reste aucune reprise prioritaire, le collecteur passe aux titres de réserve :
liquidité sous le seuil ;
capitalisation sous le seuil ;
spread supérieur au seuil ;
liquidité ou capitalisation inconnue.
Si la phase prioritaire se termine avant la limite de temps, la phase secondaire commence dans le même run. Sinon, elle reprend au prochain run de mémoire.
Pour les titres secondaires, le collecteur enregistre uniquement les historiques. Il ne demande pas les fondamentaux et les actualités, pour ne pas consommer inutilement les quotas Yahoo.
Mémoire entre plusieurs runs
La table SQLite universe_membership conserve le classement prioritaire/secondaire.
Le cache SQLite est restauré entre les exécutions GitHub Actions.
Les curseurs et files de reprise des deux phases sont enregistrés séparément dans etat_scan_progression.json.
L'univers est conservé jusqu'à 30 jours pour permettre la progression entre les runs ; les cycles se réinitialisent lorsque les deux files sont terminées.
Le TTL de réutilisation des historiques et des fondamentaux reste de 48 heures.
Pour que les historiques déjà collectés ne disparaissent pas pendant une collecte étalée sur plusieurs runs, l’export cumulatif conserve les historiques jusqu’à 7 jours. Le manifeste indique combien d’historiques prioritaires ont plus de 48 heures ; ces données archivées peuvent donc être moins récentes que le cache de réutilisation.
Artefact transmis au run 2
L'artefact contient deux répertoires séparés :
histories/ : historiques prioritaires, seuls utilisés par le scanner hors ligne ;
histories_secondary/ : historiques de réserve, archivés mais ignorés par le scanner actuel.
Le manifeste distingue les volumes prioritaires et secondaires, la phase exécutée, les reprises et l'état d'achèvement de la phase prioritaire. Le workflow mémoire vérifie la cohérence des comptages avant publication. Le workflow scanner continue à lire exclusivement histories/.
Paramètres conservés
Prix minimum : 1 €.
Prix maximum : 250 €.
Liquidité quotidienne : 25 000 €.
Capitalisation minimale : 20 M€.
Spread maximal : 2 %.
Régularité du volume historique prioritaire : 90 % sur 60 séances.
Aucun nouveau filtre ATR ; calculs ATR existants inchangés.
Vérifications
Compilation Python, tests statiques et validation YAML exécutés localement. Un test SQLite isolé vérifie que les titres prioritaires et secondaires sont exportés dans leurs répertoires respectifs. Aucun appel réel à Yahoo Finance ni run GitHub Actions n'a été exécuté localement.
