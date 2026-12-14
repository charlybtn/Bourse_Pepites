# CHANGELOG — Bourse Pépites

## [2026-12-14] — Parallélisation étendue à 8 shards

### Changements majeurs
- Passage de 4 à 8 jobs de collecte en parallèle (shards).
- Le workflow utilise `matrix.shard: [0..7]` pour diviser le travail par 8.
- Chaque shard possède son propre fichier de progression (`etat_scan_progression_shardX.json`) et ses propres branches Git (`history-store-X`).
- Le quota de vérification ISIN par shard a été ajusté à 60 pour rester sous la limite globale de 500.
- Ajout d'un job `merge` qui télécharge les 8 artefacts, les fusionne en un seul, et produit `bourse-pepites-market-data` pour le run 2.
- Temps alloué par shard porté à 170 minutes pour éviter les coupures prématurées.

### Documentation
- Mise à jour de `README.md` pour refléter l'architecture à 8 shards.
- Mise à jour de `AGENTS.md` (architecture et parallélisation).
- Recommandation d'utiliser `reset_universe=true` pour un premier run ou après modification des préfiltres.

## [2026-12-13] — Corrections de fiabilité et de cohérence

### Ajouts
- `_safe_symbol()` dans `agents_bourse.py` et `suivi.py` pour aligner la lecture offline sur `collect_market_data.safe_symbol`.
- Vérification d'intégrité post-restauration dans `persist_history.restore()`.
- `curl_cffi>=0.7.0` dans `requirements.txt`.
- Cache `.yfinance_tz_cache/` dans le workflow mémoire.
- Retry avec backoff dans `download_histories()` (3 tentatives : 5s, 10s).
- `timeout-minutes: 10` sur l'étape pytest.
- `_purge_expired_rejections()` pour nettoyer `memoire_rejets_24h.json`.
- Cache parquet (`.yfinance_parquet_cache/`) pour les réponses brutes de Yahoo.
- Téléchargement multi-thread (`threads=True`, `max_workers=10`).
- Correction de la boucle de retry pour ignorer un lot en échec (`TypeError`) sans arrêter tout le shard.

### Corrections
- Runs 38 et 78 : détection `currentPrice` dans `_quote_daily_value_eur`, vérification de l'artefact avant téléchargement.
- Condition `conclusion != 'cancelled'` sur le job de scan.
- Checkpoints WAL avant chaque sauvegarde.
- Suppression commentaire obsolète sur `import re`.
- Suppression imports inutilisés `ThreadPoolExecutor` et `as_completed`.

### Changements de comportement
- `REJECTION_TTL_HOURS` porté de 24h à 30 jours.
- `memoire_rejets_24h.json` purge automatiquement ses entrées expirées.
- `TAILLE_LOT_TELECHARGEMENT` porté à 25.
- `YAHOO_INTERVALLE_MIN_SECONDES` réduit à 2s.

### Tests
- `test_persist_restore_rejects_corrupted_fragment`
- `test_safe_symbol_consistency`
- `test_rejection_ttl_is_thirty_days`
- `test_purge_expired_rejections_exists`
- Tests fonctionnels Monte-Carlo (tendance haussière/baissière)
- Tests `_quote_daily_value_eur` et `_quote_spread_pct`

## Notes pour les futures modifications
1. `MIN_WIN_PROBABILITY = 0.60`, `MIN_NET_GAIN_EUR = 40.0`, `TAUX_BORNE_BASSE_MIN = 0.40` : barrières en dur.
2. `safe_symbol` doit rester identique dans les 3 fichiers.
3. Les fichiers `-wal` et `-shm` ne doivent jamais être mis en cache par GitHub Actions.
4. Le run 2 ne doit jamais appeler Yahoo.
5. Aucun `schedule:` dans les workflows.
6. Règles ATR à conserver telles quelles.
7. Le funnel final ne doit pas être assoupli.
8. L'architecture parallèle (8 shards) requiert de conserver `SHARD` dans l'environnement et de ne pas écraser les branches `history-store-*`.