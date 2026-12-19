# CHANGELOG — Bourse Pépites

## [2026-12-19] — Exchanges resserrés, devise EUR obligatoire, dédup par nom, incomplete propagé

- **`EXCHANGES` restreint aux 13 places principales** : `PAR, AMS, BRU, LIS, MIL, MCE, LSE, HEL, VIE, ISE, ATH, FRA, GER`. Retrait des secondaires allemandes (`BER, DUS, HAM, MUN, STU`) et des MTF (`TAL, AQS, IOB, LIT, RIS`). Effet attendu : la découverte ne ramène plus des dizaines de milliers de cotations secondaires sans historique exploitable et tient dans le budget de 60 minutes.
- **Devise EUR obligatoire** : devise absente (`devise_inconnue`) ou non-EUR (`devise_non_eur`) → trash avec TTL 7 jours. Une devise inconnue n'est jamais acceptée en `incomplete`.
- **Dédup par nom normalisé** : `_normalize_name()` + fusion dans `_dedupe_by_isin` (même signature). Fusion par ISIN quand connu, sinon par nom normalisé (≥ 4 caractères) quand au moins un des deux n'a pas d'ISIN ou que les ISIN sont identiques. Ne fusionne jamais deux ISIN différents avec le même nom. Compteurs `duplicate_isin` et `duplicate_name`.
- **Propagation `incomplete` dans `metadata.json`** : `export_cumulative_cache(output, incomplete_symbols=...)` ajoute `incomplete` et `incomplete_reasons` par symbole. Le run 2 lit ces flags et incrémente `n_incomplete_processed` correctement.
- **Diagnostics enrichis** : `duplicate_name`, `rejected_currency_unknown`, `rejected_currency`, `rejected_type`, `unknown_type` dans `SCREENER_DIAGNOSTICS` et dans le manifest shard (`screener_duplicate_name`, `screener_rejected_currency_unknown`, `screener_rejected_currency`, `screener_rejected_type`).
- **Manifest shard** : ajout de `incomplete_symbols_count`.
- **`run_discovery`** : ajout de `incomplete_count` dans `universe_manifest.json`.
- **Tests** : ajout de `test_exchanges_list_restricted_to_primary_markets`, `test_unknown_currency_is_trashed`, `test_non_eur_currency_is_trashed`, `test_dedupe_by_name_when_no_isin`, `test_dedupe_by_isin_still_works`, `test_dedupe_does_not_merge_distinct_isins_with_same_name`, `test_currency_is_mandatory_eur`, `test_offline_scanner_reads_incomplete_flag_from_metadata`.
- **Documentation** : README, AGENTS, CHANGELOG, NOTES_CORRECTIONS mis à jour.

## [2026-12-18 soir] — Choix A assumé, pas de file de reprise, near misses, incomplets acceptés

- **Choix A assumé** : `MIN_NET_GAIN_EUR` (40.0) et `MIN_WIN_PROBABILITY` (0.60) sont conservés. Ils sont désormais exposés en variables d'environnement via `Config.min_net_gain_eur` et `Config.min_win_probability`.
- **Télémétrie** : ajout de `near_misses` (10 titres les plus proches du seuil de probabilité ou de gain net) dans `derniere_execution.json`.
- **Règle 2026-12-18 — plus de file `a_verifier` ni `a_reessayer`** : les deux files sont vidées en permanence par `save_scan_progress`. Les titres avec données incomplètes sont ACCEPTÉS avec un flag `incomplete=True` et la liste des raisons dans `incomplete_reasons`. Seuls les rejets confirmés vont en `trash_memory`.
- **`agents_bourse.screener`** : les données inconnues n'envoient plus de titre en review. Elles sont acceptées avec `incomplete_reasons`. Compteur `incomplete_accepted` dans les diagnostics. `screener_bands()` filtré contre `CFG.price_min`/`price_max`.
- **`agents_bourse.discover_universe`** : nouveau champ `incomplete_symbols` propagé dans l'état et dans `universe.json`.
- **`agents_bourse.load_shard_universe`** : les files `a_verifier` et `a_reessayer` sont toujours vidées. `incomplete_symbols` conservé par shard.
- **`collect_market_data.py`** : suppression de `verify_review_tickers` et de toute la logique de review/retry. Manifest enrichi (`review_queue_disabled: true`, `retry_queue_disabled: true`, `screener_incomplete_accepted`).
- **`github_write`** : copie locale systématique au succès API (chaîne `github_write` + `git add` en Run 2 linéaire).
- **`merge_shards.py`** : `history_refresh_hours` lu depuis `bp.HISTORY_REFRESH_HOURS` ; retour 2 si `count_mismatches` sur 12/12.
- **Tests** : ajout de `test_unknown_data_are_accepted_as_incomplete_not_trashed`, `test_load_shard_universe_never_populates_review_or_retry`, `test_no_retry_or_review_queue_rule_enforced`. Suppression de `test_incomplete_responses_never_reach_trash`. Mise à jour de `test_single_universe_discovery_shared_by_shards`, `test_load_scan_universe_restarts_cleanly`, `test_collector_has_no_retry_or_review_queue`.
- **Documentation** : README, AGENTS.md, CHANGELOG, NOTES_CORRECTIONS mis à jour pour la règle 2026-12-18 et le choix A.

## [2026-12-17 soir] — TTL différencié, bandes filtrées, merge strict, doc alignée

- **TTL poubelle différencié** (`agents_bourse.TRASH_TTL_BY_REASON`) : 7 j pour les raisons volatiles (prix, spread, liquidité), 14 j pour la capitalisation, 30 j pour le reste.
- **`screener_bands()` filtré contre `CFG.price_min`/`price_max`**.
- **`github_write` : copie locale systématique** au succès API.
- **`merge_shards.py`** : `history_refresh_hours` dynamique + retour `2` si `count_mismatches` sur 12/12.
- **`collect_market_data.py`** : `_purge_parquet_cache()` appelée une seule fois au démarrage.
- **`memoire_rejets_24h.json`** : commentaire ajouté précisant que le nom est historique (TTL réel 30 j).
- **Documentation** : `GUIDE_COMPLET_DEPOT.md` réécrit ; bandeau `[OBSOLÈTE]` dans `RAPPORT_CORRECTIONS.md`.
- **Tests ajoutés** : `test_screener_uses_differentiated_trash_ttl`, `test_volatile_trash_reasons_have_shorter_ttl`, `test_screener_bands_filter_cfg_bounds`, `test_screener_bands_default_unchanged`, `test_github_write_writes_local_copy_on_success`.

## [2026-12-17] — Découverte unique, reprise exacte, mémoire sécurisée, fusion contrôlée

- Nouveau job `discover-universe` : une seule découverte par cycle, génération `universe_generation_id`, statut complet ou incomplet, reprise par tranche de prix, TTL de 30 jours appliqué aux seules générations complètes. Les shards consomment l'artefact (`--universe-file`) et ne lancent plus le screener.
- Règles de données : type ou devise absents, prix, capitalisation ou volume inconnus vont en vérification avec raison précise ; spread inconnu reste promu ; ISIN facultatif.
- `collect_market_data.py` : plus aucune mise en poubelle après réponses incomplètes ; délais progressifs (6 h à 72 h).
- `persist_history.py` réécrit : branche absente distincte d'une erreur Git, restauration vérifiée, sélection intégrité/complétude/fraîcheur avec fusion transactionnelle, sauvegarde vérifiée et publication atomique.
- `merge_shards.py` : compteurs additionnés, provenance du shard, déduplication ISIN prudente, manifest final.
- Workflows : tests bloquants avant collecte, `YAHOO_MAX_WORKERS=2`, `max-parallel: 12` explicite, compteurs Yahoo dans les manifests ; scanner : entrée `memory_run_id` et run source journalisé.
- Tests fonctionnels ajoutés (`test_pipeline_robustness.py`).

## [2026-12-16] — ISIN facultatif, documentation alignée sur 12 shards

- L'ISIN n'est plus obligatoire.
- Documentation (README, AGENTS, CHANGELOG) alignée sur 12 shards et `history-store-0` à `history-store-11`.
- `REJECTION_TTL_HOURS` porté à 30 jours.
- `VERIFICATION_MAX_PAR_RUN` porté de 500 à 2 000 par shard (obsolète depuis 2026-12-18 : plus de file de vérification).
- `persist_history.save()` refuse d'écraser une branche dont le snapshot est plus de deux fois plus gros que la base locale.

## [2026-12-14] — Parallélisation étendue à 8 shards

### Changements majeurs
- Passage de 4 à 8 jobs de collecte en parallèle (shards).
- Le workflow utilise `matrix.shard: [0..7]` pour diviser le travail par 8.
- Chaque shard possède son propre fichier de progression (`etat_scan_progression_shardX.json`) et ses propres branches Git (`history-store-X`).
- Ajout d'un job `merge` qui fusionne les 8 artefacts en un seul `bourse-pepites-market-data`.
- Temps alloué par shard porté à 170 minutes.

### Documentation
- Mise à jour de `README.md`, `AGENTS.md`.
- Recommandation d'utiliser `reset_universe=true` pour un premier run.

## [2026-12-13] — Corrections de fiabilité et de cohérence

### Ajouts
- `_safe_symbol()` dans `agents_bourse.py` et `suivi.py`.
- Vérification d'intégrité post-restauration dans `persist_history.restore()`.
- `curl_cffi>=0.7.0` dans `requirements.txt`.
- Cache `.yfinance_tz_cache/` dans le workflow mémoire.
- Retry avec backoff dans `download_histories()`.
- `timeout-minutes: 10` sur l'étape pytest.
- `_purge_expired_rejections()` pour nettoyer `memoire_rejets_24h.json`.
- Cache parquet (`.yfinance_parquet_cache/`).
- Téléchargement multi-thread.

### Corrections
- Runs 38 et 78 : détection `currentPrice` dans `_quote_daily_value_eur`.
- Condition `conclusion != 'cancelled'` sur le job de scan.
- Checkpoints WAL avant chaque sauvegarde.
- Suppression imports inutilisés.

### Changements de comportement
- `REJECTION_TTL_HOURS` porté de 24h à 30 jours.
- `TAILLE_LOT_TELECHARGEMENT` porté à 25.
- `YAHOO_INTERVALLE_MIN_SECONDES` réduit à 2s.

## Notes pour les futures modifications
1. `MIN_WIN_PROBABILITY = 0.60`, `MIN_NET_GAIN_EUR = 40.0`, `TAUX_BORNE_BASSE_MIN = 0.40` : barrières en dur (choix A assumé).
2. `safe_symbol` doit rester identique dans les 3 fichiers.
3. Les fichiers `-wal` et `-shm` ne doivent jamais être mis en cache par GitHub Actions.
4. Le run 2 ne doit jamais appeler Yahoo.
5. Aucun `schedule:` dans les workflows.
6. Règles ATR à conserver telles quelles.
7. Le funnel final ne doit pas être assoupli.
8. L'architecture parallèle (12 shards) requiert de conserver `SHARD` dans l'environnement et de ne pas écraser les branches `history-store-*`.
9. Ne jamais réintroduire de file `a_verifier` ni `a_reessayer` (règle 2026-12-18).
10. Ne jamais réintroduire les secondaires allemandes ni les MTF dans `EXCHANGES`.
11. Devise EUR obligatoire : jamais d'`incomplete` pour devise inconnue.