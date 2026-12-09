Bourse Pépites
Scanner indicatif d'actions européennes et tableau de bord PWA. Le programme ne passe aucun ordre et ne garantit aucun rendement.
Architecture d'exécution en deux workflows
.github/workflows/bourse-pepites-memoire.yml : lancement manuel ou planification du lundi au vendredi à 06:00 UTC. C'est le seul workflow qui interroge Yahoo Finance. Il collecte les historiques, puis les fondamentaux et actualités des titres ayant franchi le premier filtre technique. Il publie l'artefact bourse-pepites-market-data.
.github/workflows/bourse-pepites.yml : lancement manuel ou planification du lundi au vendredi à 07:00 UTC. Il récupère le dernier artefact mémoire réussi, non expiré et âgé de 8 heures maximum, puis lance agents_bourse.py --offline-data-dir pipeline_data.
Le second workflow ne fait aucun appel Yahoo Finance. Il vérifie la présence et la fraîcheur de l'artefact avant l'analyse. En lancement manuel, il échoue volontairement si aucun artefact suffisamment récent n'est disponible : il faut alors lancer d'abord Bourse Pepites Memoire.
GitHub Actions utilise l'UTC et peut retarder les tâches planifiées en période de charge.
Cache et reprises
Le cache SQLite partagé par les fonctions du scanner contient les historiques, les fondamentaux et les actualités. Le TTL est piloté par CACHE_TTL_HEURES (24 heures dans les workflows). Les réponses fondamentales vides sont également mises en cache pour éviter des requêtes répétées.
Les reprises sont limitées en nombre pour ne pas bloquer les nouveaux candidats. Les erreurs Yahoo et les titres non traités restent en reprise. Une mémoire distincte de rejets déterministes, avec une expiration de 24 heures, évite de re-collecter immédiatement les titres déjà écartés par les filtres du scanner. Les erreurs réseau et les échéances de temps ne sont pas mémorisées comme des rejets.
En cas de limitation/refus Yahoo (notamment 401/429 ou erreur assimilée), un coupe-circuit arrête les requêtes de la session ; les titres concernés restent à reprendre.
Fichiers principaux
agents_bourse.py : moteur d'analyse, filtres, simulations Monte-Carlo, alertes et télémétrie.
collect_market_data.py : collecte Yahoo du premier workflow et préparation de l'artefact hors ligne.
suivi.py : enregistrement des alertes, actualisation des cours, suivi de l'objectif, du stop et de l'horizon.
suivi.json : positions suivies et dates de mise à jour.
memoire_alertes.json : mémoire anti-répétition des alertes.
memoire_rejets_24h.json : rejets déterministes expirant après 24 heures.
etat_scan_progression.json : univers et curseur de reprise.
derniere_execution.json : télémétrie de la dernière exécution.
index.html, manifest.json, icon-192.png, icon-512.png : tableau de bord PWA.
requirements.txt : dépendances Python.
L'artefact pipeline_data/ est temporaire. Il contient histories/*.csv.gz, metadata.json (fondamentaux et actualités) et manifest.json. Sa rétention GitHub est de 7 jours.
Seuils et calculs financiers
Les barrières de sélection restent strictes : score technique minimal configuré, probabilité minimale de réussite d'au moins 60 %, borne basse statistique minimale de 40 % et gain net minimal de 40 €. Le préfiltre de valeur échangée est de 5 000 € par jour ; lorsque Yahoo ne fournit pas les données nécessaires au calcul, le titre est conservé plutôt que rejeté sur une donnée inconnue.
Le taux TAUX_PRELEVEMENTS est de 19 %. Les frais de courtage modélisés restent distincts : FRAIS_POURCENT vaut 0,35 % par transaction (achat et vente). Le taux de 19 % est une hypothèse appliquée au gain positif après frais, pas une garantie de couverture de la fiscalité individuelle.
Secrets GitHub requis
Dans Settings → Secrets and variables → Actions :
TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID
GITHUB_TOKEN est fourni automatiquement par GitHub Actions. Les workflows demandent contents: write pour les fichiers JSON et actions: read pour retrouver les artefacts des runs précédents.
Exécution locale
pip install -r requirements.txt
python agents_bourse.py --run-now
Pour lancer le scanner sans réseau Yahoo, il faut d'abord créer un artefact local :
python collect_market_data.py --output-dir pipeline_data --max-runtime 55
python agents_bourse.py --run-now --offline-data-dir pipeline_data
Le deuxième appel ne fait aucun appel Yahoo. Le mode offline échoue explicitement si metadata.json est absent.
Limites et précautions
Les actualités récupérées sont celles que Yahoo met à disposition au moment de la collecte ; leur couverture varie selon les titres. L'analyse de sentiment repose sur un lexique et peut mal interpréter une négation, une ironie ou le contexte d'un article. Les probabilités issues du bootstrap ne sont pas des probabilités garanties de rendement futur. Un backtest chronologique indépendant reste nécessaire avant tout usage en argent réel.
Vérifier les cours, frais réels, liquidité, fiscalité et éligibilité PEA auprès du courtier avant toute décision.