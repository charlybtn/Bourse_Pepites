Bourse Pépites — Chasseur de Pépites Screener indicatif d'actions européennes. Aucun ordre n'est passé automatiquement et aucun rendement n'est garanti. 

Architecture des exécutions 
.github/workflows/bourse-pepites-memoire.yml : run 1, déclenché manuellement ou par Cronjob.org via workflow_dispatch. Aucun schedule GitHub Actions. Il collecte les données et publie bourse-pepites-market-data. 

L'architecture utilise une parallélisation en 8 shards (GitHub Actions Matrix). Chaque shard traite environ 1/8 de l'univers pour maximiser la vitesse tout en respectant les limites de taux de Yahoo Finance. Un job "merge" final regroupe les 8 artefacts pour n'en faire qu'un seul, consommé par le run 2.

.github/workflows/bourse-pepites.yml : run 2, déclenché automatiquement à la fin du run 1 ou manuellement. Il analyse exclusivement l'artefact du run mémoire en mode offline. Le run 2 ne doit effectuer aucun appel Yahoo ni autre appel de données de marché. Les mises à jour du suivi utilisent l'artefact offline. Le run 1 est limité à 170 minutes par shard (timeout du job : 185 minutes). Le collecteur reprend les titres non traités au prochain cycle. La file a_verifier est conservée séparément et traitée par lots maximum par cycle; les titres encore inconnus sont replacés en fin de file pour éviter qu'ils bloquent les autres. Le run 2 utilise les historiques disponibles, même si la collecte est partielle, à condition qu'au moins un historique prioritaire exploitable soit présent. Le scanner est limité à 300 minutes. 

Univers et préfiltrage 
Actions ordinaires en EUR sur les places prises en charge. Prix : 1 € à 250 €. Valeur quotidienne moyenne échangée : au moins 5 000 €. Capitalisation minimale : 20 M€. Spread maximal : 2 %. Si le spread est inconnu, le titre reste dans la file de vérification et n'est pas promu. Régularité du volume : 90 % des 60 dernières séances. ISIN obligatoire et validé par contrôle de format et de clé. Déduplication des cotations par ISIN. Aucun nouveau filtre ATR. Les règles ATR existantes sont conservées. 

Yahoo Finance reste prioritaire. Si l'ISIN manque dans le screener Yahoo, le programme interroge l'API publique Aandelenpagina, sans clé, limitée à 100 requêtes/minute/IP. Seule une correspondance non ambiguë ticker/place est acceptée. Une source indisponible, une absence de correspondance ou un résultat ambigu place le titre dans la file de vérification : ce n'est pas une preuve d'absence d'ISIN. Le titre n'est mis en mémoire poubelle que si la source renvoie explicitement une ligne exacte avec ISIN et clé vides. 

Les titres rejetés par un premier filtre déterministe (prix, liquidité, capitalisation, spread, régularité du volume historique, type/devise ou ISIN absent confirmé) sont enregistrés dans la table SQLite trash_memory pendant 30 jours. Ils sont ignorés jusqu'à expiration, puis réévalués. Les données manquantes ou ambiguës ne sont jamais mises dans cette mémoire. Elles restent dans a_verifier, une file distincte de la reprise des historiques. Le run 1 vérifie un quota de titres de cette file par cycle, dans l'ordre, et ne promeut un titre que si prix, liquidité, capitalisation, spread et ISIN sont tous confirmés. 

Historique et sources de données 
Premier historique : 2 ans. Mise à jour incrémentale : delta récent avec recouvrement d'environ cinq séances pour détecter les corrections de données. Rafraîchissement cible : toutes les 3 heures. Les historiques sont conservés dans SQLite sur une fenêtre glissante d'environ 740 jours (deux ans) et exportés cumulativement; ils ne sont pas supprimés au bout de 48 heures. Le TTL de 48 heures concerne les fondamentaux et les actualités, pas la conservation de l'historique. 

Yahoo Finance est toujours interrogé en premier. Si les actualités Yahoo sont absentes, GDELT DOC 2.0 est essayé avec cache et temporisation. GDELT couvre une fenêtre glissante de trois mois. Les données complémentaires gardent leur provenance. 

Stockage permanent 
persist_history.py restaure et sauvegarde cache_bourse.sqlite3 sur des branches GitHub dédiées (history-store-0 à history-store-7 pour chaque shard). La branche est remplacée par un snapshot racine à chaque run afin de ne pas ajouter un commit de base à chaque exécution. La base est compressée puis segmentée en fragments de 90 Mio maximum. Le script vérifie PRAGMA integrity_check et refuse un snapshot compressé supérieur à 500 Mio. 

La sauvegarde permanente nécessite : contents: write dans le workflow (déjà déclaré) ; dans GitHub, Settings → Actions → General → Workflow permissions : Read and write permissions ; aucune règle de branche ne doit bloquer la création/mise à jour des branches history-store-*. 

Tableau de bord 
index.html conserve la courbe blanche du cours réel. Une seconde courbe montre la trajectoire entre le prix d'entrée et le prix cible sur l'horizon prévu. Sa couleur est recalculée à chaque actualisation à partir de la probabilité de réussite issue des simulations Monte-Carlo du scanner : verte si au moins 50 % des trajectoires simulées atteignent la cible, rouge en dessous. 

Paramètres de risque conservés 
Le funnel final de sélection n'est pas assoupli. Les barrières existantes restent en place, notamment probabilité minimale de réussite de 60 %, borne basse statistique minimale de 40 % et gain net minimal de 40 €. Le taux de prélèvements est de 19 % et les frais modélisés de courtage de 0,35 % par transaction. L'analyse est indicative uniquement. 

Première mise en service après remplacement des fichiers 
Vérifier les permissions Actions indiquées dans « Stockage permanent ». Pour un premier run ou après une modification des préfiltres, il est recommandé d'activer reset_universe=true pour reconstruire l'univers proprement. Attendre la fin du run 1 : le run 2 se déclenchera automatiquement si l'artefact contient des historiques prioritaires. Configurer Cronjob.org pour appeler le workflow mémoire toutes les 3 heures en semaine. Ne pas ajouter de schedule GitHub Actions. 