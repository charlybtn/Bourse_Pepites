Bourse Pépites — Chasseur de Pépites
Screener indicatif d'actions européennes. Aucun ordre n'est passé automatiquement et aucun rendement n'est garanti.
Architecture des exécutions
.github/workflows/bourse-pepites-memoire.yml : run 1, déclenché manuellement ou par Cronjob.org via workflow_dispatch. Aucun schedule GitHub Actions. Il collecte les données et publie bourse-pepites-market-data.
.github/workflows/bourse-pepites.yml : run 2, déclenché automatiquement à la fin du run 1 ou manuellement. Il analyse exclusivement l'artefact du run mémoire en mode offline.
Le run 2 ne doit effectuer aucun appel Yahoo ni autre appel de données de marché. Les mises à jour du suivi utilisent l'artefact offline.
Le run 1 est limité à 170 minutes (timeout du job : 180 minutes). Le collecteur reprend les titres non traités au prochain cycle. Le run 2 utilise les historiques disponibles, même si la collecte est partielle, à condition qu'au moins un historique prioritaire exploitable soit présent.
Univers et préfiltrage
Actions ordinaires en EUR sur les places prises en charge.
Prix : 1 € à 250 €.
Valeur quotidienne moyenne échangée : au moins 5 000 €.
Capitalisation minimale : 20 M€.
Spread maximal : 2 % lorsqu'il est disponible.
Régularité du volume : 90 % des 60 dernières séances.
ISIN obligatoire et validé par contrôle de format et de clé.
Déduplication des cotations par ISIN.
Aucun nouveau filtre ATR. Les règles ATR existantes sont conservées.
Yahoo Finance reste prioritaire. Si l'ISIN manque dans le screener Yahoo, le programme interroge l'API publique Aandelenpagina, sans clé, limitée à 100 requêtes/minute/IP. Seule une correspondance non ambiguë ticker/place est acceptée. Une source indisponible, une absence de correspondance ou un résultat ambigu place le titre dans la file de vérification : ce n'est pas une preuve d'absence d'ISIN. Le titre n'est mis en mémoire poubelle que si la source renvoie explicitement une ligne exacte avec ISIN et clé vides.
Les titres rejetés par un premier filtre déterministe (prix, liquidité, capitalisation, spread, régularité du volume historique, type/devise ou ISIN absent confirmé) sont enregistrés dans la table SQLite trash_memory pendant 30 jours. Ils sont ignorés jusqu'à expiration, puis réévalués. Les données manquantes ou ambiguës ne sont jamais mises dans cette mémoire.
Historique et sources de données
Premier historique : 2 ans.
Mise à jour incrémentale : delta récent avec recouvrement d'environ cinq séances pour détecter les corrections de données.
Rafraîchissement cible : toutes les 3 heures.
Les historiques sont conservés dans SQLite sur une fenêtre glissante d'environ 740 jours (deux ans) et exportés cumulativement; ils ne sont pas supprimés au bout de 48 heures.
Le TTL de 48 heures concerne les fondamentaux et les actualités, pas la conservation de l'historique.
Yahoo Finance est toujours interrogé en premier.
Si les actualités Yahoo sont absentes, GDELT DOC 2.0 est essayé avec cache et temporisation. GDELT couvre une fenêtre glissante de trois mois.
Les données complémentaires gardent leur provenance. Si l'identité, la place ou la devise ne peuvent pas être vérifiées, la donnée n'est pas utilisée.
Les sources complémentaires ne sont pas des remplacements systématiques de Yahoo et leur couverture n'est pas universelle. Aandelenpagina est crédité comme source; sa documentation précise que l'API est gratuite sans clé et limitée à 100 requêtes/minute/IP. Elle fournit également un profil d'entreprise lorsque les champs descriptifs Yahoo manquent. Les historiques OHLCV restent fournis par Yahoo tant qu'une alternative réellement automatisable, sans clé ni CAPTCHA et avec des conditions d'utilisation compatibles, n'est pas validée. GDELT impose une cadence prudente (au plus une requête toutes les cinq secondes) et ses résultats sont attribués au GDELT Project avec un lien vers https://www.gdeltproject.org/.
Stockage permanent
persist_history.py restaure et sauvegarde cache_bourse.sqlite3 sur la branche GitHub dédiée history-store. La branche est remplacée par un snapshot racine à chaque run afin de ne pas ajouter un commit de base à chaque exécution. La base est compressée puis segmentée en fragments de 90 Mio maximum (chaque fichier reste sous la limite GitHub de 100 Mo). Le script vérifie PRAGMA integrity_check et refuse un snapshot compressé supérieur à 500 Mio.
La sauvegarde permanente nécessite :
contents: write dans le workflow (déjà déclaré) ;
dans GitHub, Settings → Actions → General → Workflow permissions : Read and write permissions ;
aucune règle de branche ne doit bloquer la création/mise à jour de history-store.
La base est restaurée après le cache Actions, de sorte que la branche permanente est prioritaire. Le cache Actions reste un secours, mais ne constitue pas le stockage permanent. Si le snapshot compressé dépasse 500 Mio, il faudra migrer vers un stockage objet externe. Les anciens objets de snapshots remplacés peuvent rester temporairement dans le stockage GitHub jusqu'à son nettoyage interne.
Tableau de bord
index.html conserve la courbe blanche du cours réel. Une seconde courbe montre la trajectoire calculée entre le prix d'entrée et le prix cible sur l'horizon prévu. Sa couleur est recalculée à chaque actualisation :
verte si le rendement quotidien requis reste inférieur ou égal au 95e percentile des rendements positifs observés ;
rouge si ce niveau devient hors d'atteinte ou si l'horizon est dépassé sans objectif atteint.
Avec moins de cinq rendements positifs observés, le calcul utilise la comparaison avec la trajectoire théorique. La couleur peut donc repasser du rouge au vert lors d'un run ultérieur si les conditions s'améliorent.
Paramètres de risque conservés
Le funnel final de sélection n'est pas assoupli. Les barrières existantes restent en place, notamment probabilité minimale de réussite de 60 %, borne basse statistique minimale de 40 % et gain net minimal de 40 €. Le taux de prélèvements est de 19 % et les frais modélisés de courtage de 0,35 % par transaction. L'analyse est indicative uniquement.
Première mise en service après remplacement des fichiers
Vérifier les permissions Actions indiquées dans « Stockage permanent ».
Lancer manuellement Bourse Pepites Memoire une première fois avec reset_universe=true, afin de reconstruire l'univers selon le nouveau seuil de 5 000 € et l'ISIN obligatoire.
Attendre la fin du run 1 : le run 2 se déclenchera automatiquement si l'artefact contient des historiques prioritaires.
Configurer Cronjob.org pour appeler le workflow mémoire toutes les 3 heures en semaine. Ne pas ajouter de schedule GitHub Actions.
Fichiers principaux
agents_bourse.py : filtres, cache SQLite, indicateurs, Monte-Carlo, alertes et scanner offline.
collect_market_data.py : collecte run 1, enrichissements, export cumulatif.
market_data_sources.py : ISIN/profil Aandelenpagina et actualités GDELT.
persist_history.py : restauration et sauvegarde permanente de SQLite.
suivi.py et suivi.json : positions suivies.
index.html : tableau de bord PWA.
memoire_poubelle/README.md : description de la quarantaine SQLite.
etat_scan_progression.json : univers et curseur de reprise.
derniere_execution.json : télémétrie.
memoire_alertes.json : anti-répétition des alertes.
memoire_rejets_24h.json : mémoire de rejets du scanner final, distincte de la mémoire poubelle des préfiltres.
requirements.txt : dépendances Python.
L'artefact pipeline_data/ est temporaire (rétention de 7 jours). Il contient histories/, metadata.json et manifest.json. La base historique durable est la branche history-store, pas l'artefact temporaire.
Installation locale
pip install -r requirements.txt
python agents_bourse.py --run-now
Pour un scan offline, fournir un artefact complet créé par le collecteur :
python collect_market_data.py --output-dir pipeline_data --max-runtime 170
python agents_bourse.py --run-now --offline-data-dir pipeline_data
Limites
Les sources publiques peuvent être indisponibles, incomplètes ou retardées. Les identifiants ISIN doivent être vérifiés et les sources secondaires ne couvrent pas toutes les places. Le sentiment automatique peut mal interpréter les négations ou le contexte. Les probabilités Monte-Carlo ne sont pas des probabilités garanties de rendement. Un backtest chronologique indépendant est nécessaire avant tout usage en argent réel.