Bourse Pépites — Chasseur de Pépites Screener indicatif d'actions européennes. Aucun ordre n'est passé automatiquement et aucun rendement n'est garanti.

Architecture des exécutions
.github/workflows/bourse-pepites-memoire.yml : run 1, déclenché manuellement ou par Cronjob.org via workflow_dispatch. Aucun schedule GitHub Actions. Il collecte les données et publie bourse-pepites-market-data.

L'architecture du run 1 comporte quatre étapes : tests bloquants, découverte unique de l'univers (job discover-universe, une seule exécution du screener, génération identifiée par universe_generation_id, complète ou incomplète avec reprise par tranche de prix), collecte répartie en 12 shards (GitHub Actions Matrix, chaque shard consomme exactement l'artefact d'univers et ne lance jamais le screener), puis fusion (merge_shards.py) en un seul artefact consommé par le run 2. Si l'artefact d'univers est absent ou invalide, les shards échouent sans découverte de secours.

.github/workflows/bourse-pepites.yml : run 2, déclenché automatiquement à la fin du run 1 ou manuellement. Il analyse exclusivement l'artefact du run mémoire en mode offline. Le run 2 ne doit effectuer aucun appel Yahoo ni autre appel de données de marché. Les mises à jour du suivi utilisent l'artefact offline. Le run 1 est limité à 170 minutes par shard (timeout du job : 185 minutes). Le run 2 utilise les historiques disponibles, même si la collecte est partielle, à condition qu'au moins un historique prioritaire exploitable soit présent. Le scanner est limité à 300 minutes.

Règle 2026-12-18 : aucune file de reprise ni de vérification
Il n'existe plus de file a_verifier ni de file a_reessayer. Les deux sont vidées en permanence par save_scan_progress et ne sont jamais alimentées. Un titre dont les données sont incomplètes au screener (liquidité, capitalisation, prix, type ou devise inconnus, spread inconnu) est ACCEPTÉ dans l'univers avec un flag incomplete=True et la liste des raisons dans incomplete_reasons. Il est traité comme les autres par le run 1 (téléchargement d'historique, fondamentaux, actualités) et par le run 2 (analyse offline). Seuls les rejets confirmés (type explicitement non-EQUITY, devise explicitement non-EUR, prix explicitement hors plage, liquidité explicitement sous seuil, capitalisation explicitement sous seuil, spread explicitement trop élevé) vont en trash_memory. Un titre qui échoue au téléchargement d'historique n'est pas rejoué au prochain cycle : le curseur avance.

Univers et préfiltrage
Actions ordinaires en EUR sur les places prises en charge. Prix : 1 € à 250 €. Valeur quotidienne moyenne échangée : au moins 5 000 €. Capitalisation minimale : 20 M€. Spread maximal : 2 %. Si le spread est inconnu, le titre est promu avec un flag incomplete. Un spread connu supérieur à 2 % est rejeté. Régularité du volume : 90 % des 60 dernières séances. ISIN facultatif : validé par contrôle de format et de clé lorsqu'il existe, sans bloquer le titre s'il est absent. Déduplication des cotations par ISIN lorsqu'il est connu. Aucun nouveau filtre ATR. Les règles ATR existantes sont conservées.

Yahoo Finance reste prioritaire. Si l'ISIN manque dans le screener Yahoo, le programme interroge l'API publique Aandelenpagina, sans clé, limitée à 100 requêtes/minute/IP. Seule une correspondance non ambiguë ticker/place est acceptée.

Les titres rejetés par un filtre déterministe (prix hors plage, liquidité sous seuil, capitalisation sous seuil, spread trop élevé, régularité du volume historique, type/devise explicitement non admissible) sont enregistrés dans la table SQLite trash_memory. Le TTL dépend de la stabilité de la raison : 7 jours pour les raisons volatiles (prix hors plage, spread trop élevé, liquidité sous seuil), 14 jours pour la capitalisation, 30 jours pour les raisons stables (instrument/devise non admissible, régularité du volume). Ils sont ignorés jusqu'à expiration, puis réévalués. Les données manquantes ou ambiguës ne sont jamais mises dans cette mémoire : elles sont acceptées avec un flag incomplete.

Historique et sources de données
Premier historique : 2 ans. Mise à jour incrémentale : delta récent avec recouvrement d'environ cinq séances pour détecter les corrections de données. Rafraîchissement cible : toutes les 3 heures. Les historiques sont conservés dans SQLite sur une fenêtre glissante d'environ 740 jours (deux ans) et exportés cumulativement; ils ne sont pas supprimés au bout de 48 heures. Le TTL de 48 heures concerne les fondamentaux et les actualités, pas la conservation de l'historique.

Yahoo Finance est toujours interrogé en premier. Si les actualités Yahoo sont absentes, GDELT DOC 2.0 est essayé avec cache et temporisation. GDELT couvre une fenêtre glissante de trois mois. Les données complémentaires gardent leur provenance.

Stockage permanent
persist_history.py restaure et sauvegarde cache_bourse.sqlite3 sur des branches GitHub dédiées (history-store-0 à history-store-11 pour chaque shard, history-store-discovery pour la découverte). La branche est remplacée par un snapshot racine à chaque run afin de ne pas ajouter un commit de base à chaque exécution. La base est compressée puis segmentée en fragments de 90 Mio maximum. Le script vérifie PRAGMA integrity_check et refuse un snapshot compressé supérieur à 500 Mio.

Restauration : une branche absente autorise un premier cycle ; toute erreur Git, réseau ou d'authentification arrête le job et interdit la sauvegarde qui suivrait. La base locale ou distante est choisie par intégrité, puis complétude (lignes des tables essentielles), puis fraîcheur, avec fusion transactionnelle des lignes manquantes. Sauvegarde : snapshot construit en espace temporaire, intégrité SQLite, archive gzip, fragments et sommes de contrôle vérifiés avant publication ; le snapshot distant précédent reste intact tant que la nouvelle référence n'est pas publiée et confirmée. Une base locale de moins de 50 % du snapshot distant est refusée (FORCE_SNAPSHOT_SAVE=1 pour forcer).

La sauvegarde permanente nécessite : contents: write dans le workflow (déjà déclaré) ; dans GitHub, Settings → Actions → General → Workflow permissions : Read and write permissions ; aucune règle de branche ne doit bloquer la création/mise à jour des branches history-store-*.

Limitation Yahoo : 2 s minimum entre appels par processus, 2 threads yfinance par défaut (YAHOO_MAX_WORKERS), lots de 25 titres, coupe-circuit de 3 h. Les compteurs d'appels, de pauses et d'attente sont publiés dans les manifests.

Tableau de bord
index.html conserve la courbe blanche du cours réel. Une seconde courbe montre la trajectoire entre le prix d'entrée et le prix cible sur l'horizon prévu. Sa couleur est recalculée à chaque actualisation à partir de la probabilité de réussite issue des simulations Monte-Carlo du scanner : verte si au moins 50 % des trajectoires simulées atteignent la cible, rouge en dessous.

Paramètres de risque conservés (choix A assumé, 2026-12-18)
Le funnel final de sélection n'est pas assoupli. Les barrières existantes restent en place, notamment probabilité minimale de réussite de 60 % (MIN_WIN_PROBABILITY, exposée en variable d'environnement, valeur par défaut 0.60), borne basse statistique minimale de 40 % et gain net minimal de 40 € (MIN_NET_GAIN_EUR, exposée en variable d'environnement, valeur par défaut 40.0). Le taux de prélèvements est de 19 % et les frais modélisés de courtage de 0,35 % par transaction. L'analyse est indicative uniquement.

Choix A assumé : le seuil de 40 € de gain net après impôts et taxes et le seuil de 60 % de probabilité sont conservés. Le système est conçu comme un détecteur d'événements rares. Des runs sans alerte sont le comportement attendu. Les near_misses (10 titres les plus proches du seuil) sont publiés dans derniere_execution.json pour diagnostic.

Première mise en service après remplacement des fichiers
Vérifier les permissions Actions indiquées dans « Stockage permanent ». Pour un premier run ou après une modification des préfiltres, il est recommandé d'activer reset_universe=true pour reconstruire l'univers proprement. Attendre la fin du run 1 : le run 2 se déclenchera automatiquement si l'artefact contient des historiques prioritaires. Configurer Cronjob.org pour appeler le workflow mémoire toutes les 3 heures en semaine. Ne pas ajouter de schedule GitHub Actions.