# Règles strictes du dépôt (AGENTS.md)

## 1. Architecture réelle et verrouillée

Pipeline en deux exécutions GitHub Actions + tableau de bord PWA statique :

- `collect_market_data.py` : **Run 1 (collecte)**. S'exécute en 12 shards parallèles (matrix GitHub Actions). Consomme l'univers commun (`--universe-file`, jamais de screener par shard ; en mode `--discover-only`, exécute la découverte unique via `discover_universe`), filtre les tickers par shard (hash MD5), collecte séquentiellement sur Yahoo Finance les historiques (`2y` initial, puis deltas incrémentaux avec `threads=True`), fondamentaux et actualités (avec cache SQLite WAL), traite la file `a_verifier` (`verify_review_tickers`), limite la cadence des appels GDELT, met à jour `suivi.json` et exporte `pipeline_data/`.
- `market_data_sources.py` : **Sources publiques complémentaires** (`resolve_isin`, `fetch_aandelenpagina_profile`, `fetch_gdelt_news`, `_valid_isin`). Appelées uniquement en secours quand Yahoo est incomplet.
- `merge_shards.py` : **Fusion des shards** (`merge`, `verify`). Additionne les compteurs, conserve la provenance du shard, déduplique par ISIN (fichiers sans ISIN conservés), compare les totaux aux fichiers présents et écrit le manifest final (attendus, reçus, fusionnés, manquants, incomplets, doublons).
- `persist_history.py` : **Stockage permanent SQLite** (`restore`, `save`). Sauvegarde et restaure `cache_bourse.sqlite3` sur des branches Git dédiées (`history-store-0` à `history-store-11` et `history-store-discovery`). Une branche absente autorise un premier cycle ; une erreur Git ou réseau est fatale ; sélection intégrité, complétude, fraîcheur ; sauvegarde refusée après une restauration non vérifiée ; référence distante déplacée seulement après validation complète. Contrôle `PRAGMA integrity_check` en pré-sauvegarde et en post-restauration, checkpoint WAL avant sauvegarde.
- `agents_bourse.py` : **Moteur principal & Run 2 (scanner)**. Contient la configuration (`Config`), le schéma SQLite (`cache_connection`), la temporisation et le coupe-circuit Yahoo, le préfiltrage (`screener`), le téléchargement incrémental (`download_histories` avec retry et cache parquet), les indicateurs et scores, la simulation Monte-Carlo, l'envoi Telegram, la télémétrie, le mode offline (`--offline-data-dir`), la purge des rejets expirés (`_purge_expired_rejections`) et `_safe_symbol()`.
- `suivi.py` et `suivi.json` : **Suivi des positions** (`enregistrer_alerte`, `enregistrer_collecte`, `actualiser_suivi`). En Run 2, `actualiser_suivi` fonctionne exclusivement hors ligne (`allow_yahoo=False`).
- `index.html`, `manifest.json`, `icon-192.png`, `icon-512.png`, `.gitignore` : **Tableau de bord PWA & configuration Git**.
- Workflows & tests :
  - `.github/workflows/bourse-pepites-memoire.yml` : Run 1, `workflow_dispatch` uniquement, `timeout-minutes: 185`, `--max-runtime 170`, 12 shards via `matrix.shard: [0..11]`, cache parquet, checkpoints WAL, publication d'artefacts par shard, et job `merge` final qui fusionne les 12 artefacts en un seul `bourse-pepites-market-data`.
  - Jobs du Run 1 : `tests` (bloquants) puis `discover-universe` puis `collect` (matrice de 12, `max-parallel: 12`, `--universe-file`) puis `merge` (`merge_shards.py`).
  - `.github/workflows/bourse-pepites.yml` : Run 2, `workflow_run` (sauf si annulé) ou `workflow_dispatch`, exécution strictement hors ligne (`--max-runtime 300`), commit/push des JSON de suivi.
  - `.github/workflows/tests/test_scanner_static.py` : tests statiques. `.github/workflows/tests/test_pipeline_robustness.py` : tests fonctionnels (règles de décision, découverte et reprise, mémoire permanente, fusion, scanner hors ligne).

## 2. Fonctions, paramètres et seuils verrouillés

- **Univers & préfiltrage** : prix [1 € ; 250 €], valeur quotidienne min 5 000 €, cap min 20 M€, spread max 2 %, régularité volume 90 % sur 60 séances, ISIN facultatif (déduplication par ISIN lorsqu'il est connu).
- **Mémoire poubelle** : TTL différencié par raison via `TRASH_TTL_BY_REASON` :
  - 7 jours : `prix_hors_plage`, `spread_trop_eleve`, `liquidite_sous_seuil` (raisons volatiles, réévaluation rapide)
  - 14 jours : `capitalisation_sous_seuil`
  - 30 jours : `instrument_non_action_ou_devise_non_eur`, `instrument_non_action`, `devise_non_eur`, `regularite_volume_sous_seuil`, `default`
- **Mémoire rejets** : `REJECTION_TTL_HOURS = 30 * 24` (30 jours), purgée au début de chaque scan par `_purge_expired_rejections()`. Le fichier `memoire_rejets_24h.json` porte un nom **historique** (le TTL est de 30 jours) ; ne pas le renommer sans coordination avec les workflows et tests.
- **Historique** : `2y` initial, delta incrémental avec recouvrement ~5 séances, rafraîchissement 3h, fenêtre 740 jours.
- **Cache TTL** : 48h pour fondamentaux et actualités. Cache parquet 3h pour les réponses brutes.
- **Temporisation Yahoo** : 2s minimum, lots de 25 tickers, téléchargements multi-thread (`threads=True`, `YAHOO_MAX_WORKERS=2` par défaut).
- **Retry historiques** : 3 tentatives avec backoff 5s puis 10s par lot ; un titre dont le téléchargement échoue reste dans `a_reessayer` avec délai progressif (6 h, 12 h, 24 h, 48 h, 72 h) et n'est jamais rejeté pour ce motif. Un échec de lot n'arrête pas le shard.
- **Quota de vérification** : `VERIFICATION_MAX_PAR_RUN = 2000` par shard, borné par `--max-runtime`.
- **Univers** : une génération (`universe_generation_id`) est réutilisée 30 jours après sa complétion ; une génération incomplète reprend aux tranches non terminées et n'a pas de TTL.
- **Coupe-circuit Yahoo** : 3h, persistant (`yahoo_cooldown.json`).
- **ATR** : `STOP_ATR_MULTIPLIER = 2.0`, cible `max(target_min_pct, atr_pct * 3)`, stop `max(0.8, atr_pct * stop_atr)`. Ne jamais modifier.
- **Monte-Carlo** : 5000 simulations, blocs de 5, horizon 30, historique 500 séances, dérive sentiment ±0.0008.
- **Barrières en dur** : `MIN_WIN_PROBABILITY = 0.60`, `TAUX_BORNE_BASSE_MIN = 0.40`, `MIN_NET_GAIN_EUR = 40.0`.
- **Fiscalité/frais** : prélèvements 19 %, courtage 0,35 %/transaction.
- **Alertes** : `top_alerts = alerts[:2]`, anti-spam 30 jours.

## 2 bis. Règles métier de référence (source unique)

- L'ISIN n'est pas obligatoire à l'entrée : un titre sans ISIN est promu ; la déduplication par ISIN ne s'applique que lorsqu'il est connu.
- Donnée inconnue (prix, capitalisation, volume, type ou devise absents) : file de vérification avec raison précise, jamais la poubelle.
- Spread inconnu : titre promu ; spread connu au-dessus du seuil : rejet confirmé.
- Rejet définitif uniquement sur preuve : valeur connue hors seuils, instrument ou devise explicitement non admissible, volume irrégulier.
- Erreur temporaire ou réponse incomplète : nouvelle tentative avec délai progressif, jamais de rejet.

## 3. Interdictions absolues

- Ne jamais modifier la structure des dossiers ou renommer un fichier.
- Ne jamais changer les noms ou signatures des fonctions et classes existantes.
- Ne jamais réintroduire d'appels réseau Yahoo dans le Run 2.
- Ne jamais ajouter de bloc `schedule:` dans les workflows GitHub Actions.
- Ne jamais ajouter de dépendance dans `requirements.txt` sans demande explicite (sauf `curl_cffi` déjà présent).

## 4. Conventions techniques

- Python 3.12, `yfinance==0.2.66`, `pandas`, `numpy`, `requests`, `pytest`, `curl_cffi`.
- JSON atomique, SQLite en mode WAL.
- Vérification après modification : `pytest -q .github/workflows/tests`.