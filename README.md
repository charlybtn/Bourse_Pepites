Bourse Pépites
Scanner indicatif d'actions européennes et tableau de bord PWA. Le programme ne passe aucun ordre et ne garantit aucun rendement.
Architecture d'exécution en deux runs
`.github/workflows/bourse-pepites-memoire.yml` se déclenche manuellement ou du lundi au vendredi à 06:00 UTC. Il est le seul workflow autorisé à interroger Yahoo Finance. Il constitue l'univers, télécharge les historiques, puis récupère les fondamentaux et les actualités des titres ayant franchi le premier filtre technique. Il publie un artefact `bourse-pepites-market-data`.
À la fin du premier workflow, GitHub déclenche automatiquement `.github/workflows/bourse-pepites.yml` via `workflow_run`, uniquement si le premier run est terminé avec succès. Le second télécharge l'artefact du run déclencheur et lance `agents_bourse.py --offline-data-dir pipeline_data`.
Le second run lit exclusivement les fichiers CSV compressés et `metadata.json` de cet artefact. Il ne fait aucun appel Yahoo, ni téléchargement d'historique, ni requête de fondamentaux ou d'actualités.
La collecte conserve les historiques, fondamentaux et actualités dans le cache SQLite (TTL configuré par `CACHE_TTL_HEURES`, 24 h par défaut). Les reprises sont traitées par petits quotas pour ne pas bloquer les nouveaux candidats. En cas de limitation/refus Yahoo (401/429, crumb invalide ou lot entièrement vide), un coupe-circuit arrête les requêtes de la session ; les titres concernés restent en reprise pour un passage ultérieur.
Le second workflow ne se déclenche pas si la collecte échoue ou ne publie pas l'artefact. Le premier workflow est planifié les jours ouvrés à 06:00 UTC (07:00 en hiver et 08:00 en été à Paris). GitHub Actions peut retarder les tâches planifiées en période de charge.
Fichiers
`agents_bourse.py` : moteur d'analyse et de sélection, simulations Monte-Carlo et alertes.
`collect_market_data.py` : collecte Yahoo réservée au premier run et préparation de l'artefact hors ligne.
`suivi.py` : suivi des alertes envoyées et actualisation du tableau de bord.
`suivi.json` : positions suivies.
`memoire_alertes.json` : mémoire anti-répétition.
`etat_scan_progression.json` : univers et curseur de reprise du scan.
`derniere_execution.json` : télémétrie de la dernière exécution.
`index.html`, `manifest.json`, `icon-192.png`, `icon-512.png` : tableau de bord PWA.
`requirements.txt` : dépendances Python.
L'artefact `pipeline_data/` est temporaire et n'est pas committé. Il contient `histories/*.csv.gz`, `metadata.json` (fondamentaux et actualités) et `manifest.json`. Sa rétention GitHub est d'un jour.
Actualités dans les 5 000 trajectoires
Le premier run récupère le flux d'actualités Yahoo disponible pour les titres ayant déjà franchi le score technique minimal. Le deuxième run déduplique les titres d'articles, pondère leur sentiment lexical positif/négatif par leur fraîcheur, puis ajoute un ajustement de dérive aux rendements de chaque trajectoire. L'ajustement est borné à +/- 0,08 % par séance. Les actualités favorables poussent donc mécaniquement la dérive simulée vers le haut ; les actualités défavorables la poussent vers le bas ; l'absence de signal ne modifie pas les rendements.
Cette analyse est un indicateur lexical simple, pas une compréhension exhaustive du contexte journalistique. Le flux Yahoo expose un ensemble limité d'articles récents et ne constitue pas un historique exhaustif de toute la presse. Les scores et probabilités restent des estimations.
Seuils et calculs financiers
Les barrières de sélection existantes sont conservées : score technique minimum, probabilité de réussite minimale de 60 %, borne basse statistique minimale de 40 % et gain net minimal de 40 €. Le nombre d'alertes n'est pas augmenté artificiellement.
Le taux `TAUX_PRELEVEMENTS` passe de 18,6 % à 19 %. Les frais de courtage modélisés restent distincts : `FRAIS_POURCENT` vaut 0,35 % par transaction (achat et vente). Le taux de 19 % est une hypothèse de prélèvement sur le gain positif après frais, pas une garantie de couverture de tous les frais ou de la fiscalité individuelle.
Secrets GitHub requis
Dans Settings → Secrets and variables → Actions :
`TELEGRAM_BOT_TOKEN`
`TELEGRAM_CHAT_ID`
`GITHUB_TOKEN` est fourni automatiquement par GitHub Actions. Les workflows demandent `contents: write` pour les fichiers JSON et `actions: read` pour récupérer l'artefact du run précédent.
Exécution locale
```bash
pip install -r requirements.txt
python agents_bourse.py --run-now
```
Pour lancer le scanner sans réseau Yahoo, il faut d'abord disposer d'un dossier d'artefact créé par `collect_market_data.py` :
```bash
python collect_market_data.py --output-dir pipeline_data --max-runtime 55
python agents_bourse.py --run-now --offline-data-dir pipeline_data
```
Le deuxième appel ne fait aucun appel Yahoo. Le mode offline échoue explicitement si `metadata.json` est absent.
Limites et précautions
Les actualités récupérées sont celles que Yahoo met à disposition au moment du premier run ; leur couverture peut varier selon le titre.
L'analyse de sentiment repose sur un lexique et peut mal interpréter une négation, une ironie ou le contexte d'un article.
Les probabilités issues du bootstrap ne sont pas des probabilités garanties de rendement futur. Un backtest chronologique indépendant reste nécessaire avant tout usage en argent réel.
Vérifier les cours, frais réels, liquidité, fiscalité et éligibilité PEA auprès du courtier avant toute décision.
