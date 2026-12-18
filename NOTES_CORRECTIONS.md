Notes de déploiement (état actuel)
Fichiers modifiés par cette série de corrections : agents_bourse.py, collect_market_data.py, persist_history.py, merge_shards.py (nouveau), .github/workflows/bourse-pepites-memoire.yml, .github/workflows/bourse-pepites.yml, .github/workflows/tests/test_scanner_static.py, .github/workflows/tests/test_pipeline_robustness.py (nouveau), README.md, AGENTS.md, CHANGELOG.md, GUIDE_COMPLET_DEPOT.md.
Les fichiers d'état de progression actuels sont etat_scan_progression_shard0.json à etat_scan_progression_shard11.json (un par shard). Il n'existe plus de fichier etat_scan_progression.json unique.
Premier run après déploiement : lancer manuellement Bourse Pepites Memoire, avec reset_universe=true pour constituer une première génération d'univers commune. Les shards reconstruisent alors leur état à partir de cette génération ; l'historique SQLite permanent est conservé.
Résultat attendu dans le journal : une seule découverte (job discover-universe), puis pour chaque shard le nombre de titres prioritaires (dont incomplets acceptés).
Le run 2 utilise exactement les artefacts du run mémoire qui l'a déclenché et refuse un artefact absent, illisible ou sans historique.

---
Notes complémentaires (17/12/2026)

Nom historique : memoire_rejets_24h.json — le TTL réel est de 30 jours (REJECTION_TTL_HOURS = 30 * 24). Le suffixe "_24h" est un vestige. Ne pas renommer sans coordination.

TTL poubelle différencié : les raisons volatiles (prix_hors_plage, spread_trop_eleve, liquidite_sous_seuil) sont conservées 7 jours, capitalisation_sous_seuil 14 jours, les raisons stables 30 jours. Voir agents_bourse.TRASH_TTL_BY_REASON.

---
Notes complémentaires (18/12/2026 soir) — choix A + règle 2026-12-18

Choix A assumé : MIN_NET_GAIN_EUR (40.0) et MIN_WIN_PROBABILITY (0.60) sont conservés. Ils sont désormais exposés en variables d'environnement via Config.min_net_gain_eur et Config.min_win_probability. Des runs sans alerte sont normaux : le système est un détecteur d'événements rares.

Règle 2026-12-18 : aucune file a_verifier ni a_reessayer.
- Les titres avec données incomplètes (liquidité, capitalisation, prix, type, devise, spread inconnus) sont ACCEPTÉS dans l'univers avec un flag incomplete=True et la liste des raisons dans incomplete_reasons.
- Le flag incomplete est propagé dans screener → discover_universe → universe.json → load_shard_universe → state["incomplete_symbols"] → run_scan.
- save_scan_progress force state["a_reessayer"] = [] et state["a_verifier"] = [] à chaque sauvegarde.
- verify_review_tickers est supprimée de collect_market_data.py.
- Les fonctions retry_register, retry_is_due, retry_delay_hours existent pour compatibilité mais ne sont plus utilisées en production.
- Seuls les rejets confirmés (type non-EQUITY, devise non-EUR, prix hors plage, liquidité sous seuil, capitalisation sous seuil, spread trop élevé, régularité volume insuffisante) vont en trash_memory.

Near misses : ajout de near_misses dans derniere_execution.json (10 titres les plus proches du seuil de probabilité ou de gain net). Permet de diagnostiquer un run à 0 alerte sans relancer manuellement.

Vérification recommandée après déploiement : pytest -q .github/workflows/tests. Les nouveaux tests couvrent le TTL différencié, le filtrage des bandes par CFG, la copie locale de github_write, l'acceptation des données incomplètes, l'absence de file de reprise/vérification.