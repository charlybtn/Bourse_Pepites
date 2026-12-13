# Règles strictes du dépôt (AGENTS.md)

## 1. Architecture réelle et verrouillée

Pipeline en deux exécutions GitHub Actions + tableau de bord PWA statique :

- `collect_market_data.py` : **Run 1 (collecte)**. Charge/reconstruit l'univers via `agents_bourse.py`, collecte séquentiellement sur Yahoo Finance les historiques (`2y` initial, puis deltas incrémentaux), fondamentaux et actualités (avec cache SQLite WAL), traite la file `a_verifier` (`verify_review_tickers` avec vérification ISIN, liquidité, spread, capitalisation et devise), limite la cadence des appels GDELT (`GDELT_MIN_INTERVAL = 5.2` s), met à jour `suivi.json` (`actualiser_suivi`, `enregistrer_collecte`) et exporte cumulativement `pipeline_data/` (`histories/*.csv.gz`, `metadata.json`, `manifest.json`). Ne doit jamais consulter `memoire_rejets_24h.json` ni télécharger d'historiques secondaires.
- `market_data_sources.py` : **Sources publiques complémentaires** (`resolve_isin`, `fetch_aandelenpagina_profile`, `fetch_gdelt_news`, `_valid_isin`). Appelées uniquement en secours quand Yahoo est incomplet, avec temporisation, cooldown et cache. Ne remplacent jamais Yahoo Finance ni une donnée d'identité non vérifiable.
- `persist_history.py` : **Stockage permanent SQLite** (`restore`, `save`). Sauvegarde et restaure `cache_bourse.sqlite3` sur la branche Git dédiée `history-store` (snapshot racine gzip fragmenté en morceaux de `90 Mio` max, plafond `500 Mio`, contrôle `PRAGMA integrity_check` en pré-sauvegarde et en post-restauration, checkpoint WAL avant sauvegarde).
- `agents_bourse.py` : **Moteur principal & Run 2 (scanner)**. Contient la configuration (`Config`), le schéma et les accès SQLite (`cache_connection`), la temporisation et le coupe-circuit Yahoo (`wait_for_yahoo_request`, `is_yahoo_rate_limit_error`, `open_yahoo_circuit`, `yahoo_circuit_is_open`), le préfiltrage (`screener`, `_isin_for_quote`, `_quote_daily_value_eur`, `_quote_spread_pct`, `history_volume_coverage`), le téléchargement incrémental (`download_histories`), le calcul d'indicateurs et de scores (`clean_history`, `indicators`, `resolve_targets`, `technical_score`, `fundamental_score`, `combine_score`, `pea_eligible`, `news_sentiment`), la simulation Monte-Carlo (`bootstrap_probability`, `wilson_lower`, `derive_probability_min`), l'envoi Telegram (`send_telegram`, `format_alerts`), la télémétrie (`write_telemetry`), le mode strictement hors ligne (`--offline-data-dir`) et la GUI Tkinter optionnelle (`launch_gui`). Contient aussi `_safe_symbol()` (identique à `collect_market_data.safe_symbol` et `suivi._safe_symbol`) pour la lecture des fichiers d'historiques offline.
- `suivi.py` et `suivi.json` : **Suivi des positions** (`enregistrer_alerte`, `enregistrer_collecte`, `actualiser_suivi`). Lit/écrit `suivi.json` localement et via l'API GitHub (en vérifiant HTTP 200/201). En Run 2, `actualiser_suivi` fonctionne exclusivement hors ligne (`allow_yahoo=False`) depuis `pipeline_data/histories/` ou SQLite. Contient aussi `_safe_symbol()` (identique à `collect_market_data.safe_symbol` et `agents_bourse._safe_symbol`).
- `index.html`, `manifest.json`, `icon-192.png`, `icon-512.png`, `.gitignore` : **Tableau de bord PWA & configuration Git**. Lit `suivi.json` et `derniere_execution.json`, affiche `collecte_maj`, `maj` et le dernier scan, conserve les hypothèses `19 %` de prélèvements et `0,35 %` de frais par ordre, et trace la courbe blanche explicite du cours réel (`stroke="#ffffff"` sur fond sombre) ainsi que la trajectoire cible dynamique verte/rouge pilotée par Monte-Carlo (`trajectoryColor` calculé depuis `probability` = `a.p_win`, avec `targetPoints`).
- Workflows & tests :
  - `.github/workflows/bourse-pepites-memoire.yml` : Run 1, déclenchement `workflow_dispatch` uniquement (aucun `schedule:` GitHub Actions), `timeout-minutes: 180`, `--max-runtime 170`, `contents: write`, restauration/sauvegarde `history-store` + cache Actions (`.yfinance_tz_cache/`, `yahoo_cooldown.json`, `cache_bourse.sqlite3` sans les fichiers `-wal`/`-shm`), checkpoints WAL avant sauvegarde permanente et avant cache Actions, exécution `pytest -q .github/workflows/tests`, publication systématique de l'artefact `bourse-pepites-market-data` (rétention 7 jours) si `pipeline_data/manifest.json` existe.
  - `.github/workflows/bourse-pepites.yml` : Run 2, déclenchement `workflow_run` (sur `Bourse Pepites Memoire`, sauf si annulé) ou `workflow_dispatch`, validation de fraîcheur (< 48 h) et de cohérence de l'artefact, exécution strictement hors ligne (`--run-now --offline-data-dir pipeline_data --max-runtime 300`), commit/push des JSON de suivi.
  - `.github/workflows/tests/test_scanner_static.py` : suite de tests statiques et fonctionnels devant impérativement passer après toute modification.
- Fichiers d'état JSON : `etat_scan_progression.json` (univers + curseur de reprise), `derniere_execution.json` (télémétrie), `memoire_alertes.json` (anti-spam 30 jours), `memoire_rejets_24h.json` (rejets du scanner final sur 24 h), `suivi.json`.

## 2. Fonctions, paramètres et seuils verrouillés

### Paramètres et barrières à ne pas assouplir ni modifier sans demande explicite
- **Univers & préfiltrage** (`agents_bourse.py`, `bourse-pepites-memoire.yml`) :
  - `quoteType == "EQUITY"`, `currency == "EUR"`, places `EXCHANGES` compatibles `yfinance==0.2.66` (ne pas réintroduire `HAN`, `EUX`, `MAD`, `ENX`, `TLO`, `DXE`).
  - Prix : `PRIX_MIN = 1.0`, `PRIX_MAX = 250.0` €.
  - Liquidité quotidienne minimale : `PRE_FILTRE_VALEUR_JOUR_MIN = 5_000`, `VALEUR_JOUR_MIN = 5_000` €.
  - Capitalisation minimale : `CAPITALISATION_MIN_EUR = 20_000_000` €.
  - Spread maximal : `SPREAD_MAX_PCT = 2.0` % (lorsque `bid`/`ask` sont disponibles).
  - Régularité du volume : `SEANCES_AVEC_VOLUME_MIN = 0.90` sur les `60` dernières séances (`history_volume_coverage`).
  - ISIN obligatoire validé par `_valid_isin()` et déduplication par ISIN.
  - Quarantaine SQLite `trash_memory` de `30` jours (`30 * 86400`) pour les rejets déterministes uniquement ; données manquantes/ambiguës placées dans `a_verifier`, jamais mises en poubelle.
- **Historique, cache et cadence** :
  - Historique initial `period="2y"`, puis delta incrémental (`start=start_date` avec recouvrement ~5 séances / 8 jours), rafraîchissement `HISTORY_REFRESH_HOURS = 3.0`, fenêtre glissante conservée `740` jours.
  - `CACHE_TTL_HEURES = 48` (fondamentaux et actualités uniquement ; les réponses fondamentales vides `{}` sont mises en cache).
  - Temporisation Yahoo partagée `YAHOO_INTERVALLE_MIN_SECONDES = 5.0`, téléchargements séquentiels (`threads=False`), `TAILLE_LOT_TELECHARGEMENT = 10` (borné à `50` max dans `collect_market_data.py`), `screener_workers = 1`.
  - Coupe-circuit Yahoo persistant de `YAHOO_COOLDOWN_HOURS = 3` (`yahoo_cooldown.json`) ouvert uniquement sur erreur de rate-limit/auth (`401`, `403`, `429`), jamais sur erreur générique news/fondamentaux ni sur réponse historique vide.
  - Aandelenpagina : `AANDELENPAGINA_MIN_INTERVAL = 0.62` s ; GDELT : `GDELT_MIN_INTERVAL = 5.2` s.
- **Scoring, ATR, Monte-Carlo et barrières de risque** :
  - `SCORE_MIN = 50`, `combine_score` (`0.7 * tech + 0.3 * fund`, plafonné à `min(tech, 60)` si fondamental insuffisant).
  - Règles ATR conservées sans filtre ATR supplémentaire (`STOP_ATR_MULTIPLIER = 2.0`, cible `max(target_min_pct, atr_pct * 3)`, stop `max(0.8, atr_pct * stop_atr)`).
  - Bootstrap par blocs : `HORIZON_SEANCES = 30`, `NB_TRAJECTOIRES = 5000`, `SIM_BLOC = 5`, `SIM_HISTORIQUE_SEANCES = 500`, dérive sentiment bornée à `±0.0008` par séance.
  - Barrières en dur : `MIN_WIN_PROBABILITY = 0.60`, `TAUX_BORNE_BASSE_MIN = 0.40` (Wilson `z = 1.645`), `MIN_NET_GAIN_EUR = 40.0` €.
  - Coûts et fiscalité : `BUDGET_PAR_TRADE = 250.0` €, `FRAIS_POURCENT = 0.35` %, `TAUX_PRELEVEMENTS = 0.19` (19 %).
  - Alertes & mémoires : `top_alerts = alerts[:2]`, `DELAI_ANTI_SPAM_JOURS = 30` (`memoire_alertes.json`), `REJECTION_TTL_HOURS = 24` (`memoire_rejets_24h.json`).

## 3. Interdictions absolues
- NE JAMAIS modifier la structure des dossiers ou renommer un fichier.
- NE JAMAIS changer les noms ou les signatures des fonctions et classes existantes (`Config`, `screener`, `download_histories`, `get_fundamental_info`, `fetch_news`, `export_cumulative_cache`, `resolve_isin`, `fetch_gdelt_news`, `fetch_aandelenpagina_profile`, `restore`, `save`, `enregistrer_alerte`, `enregistrer_collecte`, `actualiser_suivi`, `run_scan`, `verify_review_tickers`, `_safe_symbol`, etc.).
- NE JAMAIS réintroduire d'appels réseau Yahoo dans le Run 2 (`--offline-data-dir`, `actualiser_suivi`, `bourse-pepites.yml`) ni ajouter de bloc `schedule:` dans les workflows GitHub Actions.
- NE JAMAIS ajouter ou mettre à jour de dépendance dans `requirements.txt` sans demande explicite (conserver `yfinance==0.2.66`).
- Modifier UNIQUEMENT ce qui est explicitement demandé, sans réécrire le reste des fichiers.

## 4. Conventions techniques et vérification
- Langage : Python 3.12 (compatible 3.11+) ; dépendances : `yfinance==0.2.66`, `pandas`, `numpy`, `requests`, `pytest`, `curl_cffi` (dépendance HTTP de yfinance).
- Format des données échangées : dictionnaires Python, JSON atomique (`atomic_json`), DataFrames `pandas` standard et base SQLite locale en mode `WAL`.
- Après toute modification de code, workflow ou test, vérifier avec `pytest -q .github/workflows/tests`.