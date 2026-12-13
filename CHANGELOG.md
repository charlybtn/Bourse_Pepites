# CHANGELOG — Bourse Pépites

Historique des corrections et modifications notables du dépôt.
Chaque entrée documente une modification fonctionnelle ou une correction de bug
afin d'éviter la réintroduction de problèmes déjà résolus.

## [2026-12-13] — Corrections de fiabilité et de cohérence

### Ajouts
- Ajout de `_safe_symbol()` dans `agents_bourse.py` et `suivi.py`
  pour aligner la lecture offline sur l'export de `collect_market_data.py`.
  Corrige le risque de perte silencieuse d'historiques pour les tickers
  contenant des caractères spéciaux (ex. `ABC^D` → `ABC_D.csv.gz`).
- Ajout d'une vérification d'intégrité **post-restauration** dans
  `persist_history.restore()` : une base restaurée corrompue est supprimée
  au lieu d'être propagée.
- Ajout de `curl_cffi>=0.7.0` dans `requirements.txt` (dépendance HTTP de
  yfinance 0.2.66).
- Ajout du cache `.yfinance_tz_cache/` dans les workflows pour éviter
  les échecs massifs de téléchargement d'historiques liés à un cache
  timezone yfinance corrompu entre deux runs.
- Ajout d'un retry avec backoff exponentiel (3 tentatives : 5s puis 10s)
  dans `download_histories()`, avant de considérer un lot comme définitivement
  échoué. Réduit l'impact des throttles silencieux Yahoo.
- Ajout de `timeout-minutes: 10` sur l'étape `pytest` du workflow mémoire.
- Ajout d'une fonction `_purge_expired_rejections()` pour nettoyer
  physiquement les entrées expirées du fichier `memoire_rejets_24h.json`.

### Corrections
- **Runs 38 et 78** (voir `RAPPORT_CORRECTIONS.md`) :
  - Run 38 : `_quote_daily_value_eur()` ne reconnaissait pas `currentPrice`,
    bloquant la promotion de titres en file de vérification.
  - Run 78 : le run 2 tentait de télécharger un artefact inexistant après
    un run mémoire échoué. Vérification systématique de l'artefact avant
    téléchargement.
- **Workflow `bourse-pepites.yml`** : ajout d'une condition pour ne pas
  lancer le scanner si le run mémoire a été annulé (`conclusion != 'cancelled'`).
- **Checkpoints WAL** ajoutés avant chaque sauvegarde (cache Actions et
  branche `history-store`) pour éviter la corruption SQLite en CI.
- Suppression du commentaire obsolète `# Ajouté pour la découpe des phrases`
  sur `import re` dans `agents_bourse.py`.
- Suppression des imports inutilisés `ThreadPoolExecutor` et `as_completed`
  dans `agents_bourse.py` (les téléchargements sont séquentiels).

### Changements de comportement
- `REJECTION_TTL_HOURS` porté de 24 h à 30 jours (`30 * 24`).
  Les rejets du scanner final sont désormais mémorisés un mois.
  Le fichier `memoire_rejets_24h.json` conserve son nom pour compatibilité
  (règle de non-renommage des fichiers), mais son contenu est purgé
  automatiquement au début de chaque scan.

### Tests
- Ajout de `test_persist_restore_rejects_corrupted_fragment` : vérifie
  qu'un fragment corrompu est rejeté avant d'écraser la base locale.
- Ajout de `test_safe_symbol_consistency` : vérifie que les trois
  implémentations de `safe_symbol` produisent le même résultat.
- Ajout de `test_rejection_ttl_is_thirty_days` et
  `test_purge_expired_rejections_exists` pour valider les changements
  de TTL et de purge.
- Ajout de tests fonctionnels Monte-Carlo (tendance haussière/baissière)
  et de tests sur les helpers `_quote_daily_value_eur` / `_quote_spread_pct`.

## [2026-12-11] — Refonte des préfiltres et de la mémoire poubelle

### Changements majeurs
- Introduction de la mémoire poubelle SQLite `trash_memory` (30 jours)
  pour les rejets déterministes uniquement. Les données manquantes ou
  ambiguës restent dans `a_verifier`.
- Suppression des historiques secondaires : les titres rejetés par un
  préfiltre ne sont plus téléchargés.
- Amélioration de la file `a_verifier` : séparation stricte avec
  `a_reessayer`, rotation pour éviter la famine.

## [2026-12-04] — Consolidation et correctifs

### Correctifs
- Correction de la dérive du sentiment dans `bootstrap_probability`
  (dérive plafonnée à ±0,0008 par séance).
- Fix du cache fondamental : les réponses vides `{}` sont désormais mises
  en cache pour ne pas être réinterrogées à chaque run.

---

## Notes pour les futures modifications

Rappels importants à ne pas casser :

1. `MIN_WIN_PROBABILITY = 0.60`, `MIN_NET_GAIN_EUR = 40.0`,
   `TAUX_BORNE_BASSE_MIN = 0.40` : **barrières en dur**, jamais
   configurables par variable d'environnement.
2. `safe_symbol` doit rester identique dans `agents_bourse.py`,
   `collect_market_data.py` et `suivi.py`. Un test
   (`test_safe_symbol_consistency`) vérifie cette cohérence.
3. Les fichiers `-wal` et `-shm` ne doivent **jamais** être mis en cache
   par GitHub Actions.
4. Le run 2 ne doit **jamais** appeler Yahoo (mode `--offline-data-dir`).
5. Aucun `schedule:` dans les workflows GitHub Actions (déclenchement
   manuel ou via Cronjob.org).
6. Les règles ATR (`STOP_ATR_MULTIPLIER`, cible `max(target_min_pct, atr_pct * 3)`,
   stop `max(0.8, atr_pct * stop_atr)`) doivent être conservées telles quelles.
7. Le funnel final (`SCORE_MIN`, `MIN_NET_GAIN_EUR`, `MIN_WIN_PROBABILITY`,
   `TAUX_BORNE_BASSE_MIN`) ne doit pas être assoupli sans demande explicite.