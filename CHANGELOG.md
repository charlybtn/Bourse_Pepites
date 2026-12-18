# CHANGELOG — Bourse Pépites

## [2026-12-17 soir] — TTL différencié, bandes filtrées, merge strict, doc alignée

- **TTL poubelle différencié** (`agents_bourse.TRASH_TTL_BY_REASON`) : 7 j pour les raisons volatiles (prix, spread, liquidité), 14 j pour la capitalisation, 30 j pour le reste. Évite d'exclure durablement un titre sur une valeur transitoire.
- **`screener_bands()` filtré contre `CFG.price_min`/`price_max`** : les bandes hors plage ne sont plus interrogées (économie de quota Yahoo).
- **`github_write` : copie locale systématique** au succès API → la chaîne `github_write` + `git add` en Run 2 devient linéaire (plus de dépendance tacite).
- **`merge_shards.py`** : `history_refresh_hours` lu depuis `agents_bourse.HISTORY_REFRESH_HOURS` (plus de hardcode 3.0) ; retour `2` si `count_mismatches` sur 12/12 (échec au merge, pas au run 2).
- **`collect_market_data.py`** : `_purge_parquet_cache()` appelée une seule fois au démarrage (au lieu de chaque `download_histories`) ; `exchange.strip()` dans `verify_review_tickers`.
- **`memoire_rejets_24h.json`** : commentaire ajouté précisant que le nom est historique (TTL réel 30 j). Ne pas renommer.
- **Documentation** : `GUIDE_COMPLET_DEPOT.md` réécrit (valeurs 185 min, 2 s, 2 000 vérifs, note de source de vérité) ; bandeau `[OBSOLÈTE]` dans `RAPPORT_CORRECTIONS.md` ; `README.md` et `AGENTS.md` mis à jour pour le TTL différencié.
- **Tests ajoutés** : `test_screener_uses_differentiated_trash_ttl`, `test_volatile_trash_reasons_have_shorter_ttl`, `test_screener_bands_filter_cfg_bounds`, `test_screener_bands_default_unchanged`, `test_github_write_writes_local_copy_on_success`.

## [2026-12-17] — Découverte unique, reprise exacte, mémoire sécurisée, fusion contrôlée

- Nouveau job `discover-universe` : une seule découverte par cycle, génération `universe_generation_id`, statut complet ou incomplet, reprise par tranche de prix, TTL de 30 jours appliqué aux seules générations complètes. Les shards consomment l'artefact (`--universe-file`) et ne lancent plus le screener ; artefact absent ou invalide = échec sans découverte de secours.
- Règles de données : type ou devise absents, prix, capitalisation ou volume inconnus vont en vérification avec raison précise ; spread inconnu reste promu ; ISIN facultatif.
- `collect_market_data.py` : plus aucune mise en poubelle après réponses incomplètes ; délais progressifs (6 h à 72 h) pour les vérifications et les reprises d'historique, avec tentatives, dernière erreur et prochaine date.
- `persist_history.py` réécrit : branche absente distincte d'une erreur Git, restauration vérifiée, sélection intégrité/complétude/fraîcheur avec fusion transactionnelle, sauvegarde vérifiée et publication atomique, snapshot précédent préservé.
- `merge_shards.py` : compteurs additionnés, provenance du shard, déduplication ISIN prudente, manifest final (attendus, reçus, fusionnés, manquants, incomplets, doublons, écarts de comptage).
- Workflows : tests bloquants avant collecte, `YAHOO_MAX_WORKERS=2`, `max-parallel: 12` explicite, compteurs Yahoo dans les manifests ; scanner : entrée `memory_run_id` et run source journalisé.
- Tests fonctionnels ajoutés (`test_pipeline_robustness.py`).
- Migration : lancer le run 1 avec `reset_universe=true` une première fois ; les états des shards sont reconstruits depuis la première génération commune.

## [2026-12-16] — ISIN facultatif, documentation alignée sur 12 shards

- L'ISIN n'est plus obligatoire : un titre sans ISIN n'est plus rejeté ni mis en vérification (`screener` et `verify_review_tickers`). La déduplication par ISIN ne s'applique qu'aux titres dont l'ISIN est connu.
- Documentation (README, AGENTS, CHANGELOG) alignée sur 12 shards et `history-store-0` à `history-store-11`.
- `REJECTION_TTL_HOURS` porté à 30 jours (`30 * 24`) dans `agents_bourse.py`, conformément à AGENTS.md ; test renommé `test_rejection_ttl_is_thirty_days`.
- `VERIFICATION_MAX_PAR_RUN` porté de 500 à 2 000 par shard. Cadence Yahoo inchangée (2 s minimum entre appels par shard, un runner et une IP par shard) : le débit par IP ne change pas, seule la durée d'utilisation augmente. L'échéance `--max-runtime 170` arrête proprement la vérification, et le coupe-circuit Yahoo de 3 h reste actif.
- `persist_history.save()` refuse d'écraser une branche dont le snapshot est plus de deux fois plus gros que la base locale (`FORCE_SNAPSHOT_SAVE=1` pour forcer).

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
8. L'architecture parallèle (12 shards) requiert de conserver `SHARD` dans l'environnement et de ne pas écraser les branches `history-store-*`.