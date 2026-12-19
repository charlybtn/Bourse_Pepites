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
- Les titres avec données incomplètes (liquidité, capitalisation, prix, type inconnus) sont ACCEPTÉS dans l'univers avec un flag incomplete=True et la liste des raisons dans incomplete_reasons.
- Le flag incomplete est propagé dans screener → discover_universe → universe.json → load_shard_universe → state["incomplete_symbols"] → run_scan → export_cumulative_cache → metadata.json → run 2.
- save_scan_progress force state["a_reessayer"] = [] et state["a_verifier"] = [] à chaque sauvegarde.
- verify_review_tickers est supprimée de collect_market_data.py.
- Les fonctions retry_register, retry_is_due, retry_delay_hours existent pour compatibilité mais ne sont plus utilisées en production.
- Seuls les rejets confirmés (type non-EQUITY, devise absente ou non-EUR, prix hors plage, liquidité sous seuil, capitalisation sous seuil, spread trop élevé, régularité volume insuffisante) vont en trash_memory.

Near misses : ajout de near_misses dans derniere_execution.json (10 titres les plus proches du seuil de probabilité ou de gain net). Permet de diagnostiquer un run à 0 alerte sans relancer manuellement.

---
Notes complémentaires (19/12/2026) — exchanges resserrés, devise EUR obligatoire, dédup par nom

Contexte : les logs du run du 18/12 ont montré que la découverte ne bouclait que 1/6 tranches en 60 minutes, avec ~34 700 résultats sur les tranches 1-15 €, et que 90 % des historiques téléchargés étaient insuffisants (1 séance). Cause : les cotations secondaires allemandes (.SG, .MU, .HM, .DU, .F) et MTF sont renvoyées en masse par Yahoo pour chaque petite société, sans historique quotidien exploitable.

Corrections appliquées :
- EXCHANGES restreint aux 13 places principales : PAR, AMS, BRU, LIS, MIL, MCE, LSE, HEL, VIE, ISE, ATH, FRA, GER. Retrait de BER, DUS, HAM, MUN, STU, TAL, AQS, IOB, LIT, RIS.
- Devise obligatoire EUR : devise absente (devise_inconnue) ou non-EUR (devise_non_eur) → trash avec TTL 7 jours. Une devise inconnue n'est jamais acceptée en incomplete.
- Dédup par nom normalisé : _normalize_name() + fusion dans _dedupe_by_isin. Fusion par ISIN quand connu, sinon par nom normalisé (≥ 4 caractères) quand au moins un des deux n'a pas d'ISIN ou que les ISIN sont identiques. Ne fusionne jamais deux ISIN différents avec le même nom.
- Propagation incomplete dans metadata.json : export_cumulative_cache(output, incomplete_symbols=...) ajoute incomplete et incomplete_reasons par symbole. Le run 2 lit ces flags et n_incomplete_processed est correct.
- Diagnostics enrichis : duplicate_name, rejected_currency_unknown, rejected_currency, rejected_type, unknown_type dans SCREENER_DIAGNOSTICS et dans le manifest shard.

Vérification recommandée après déploiement : pytest -q .github/workflows/tests.

---
Notes complémentaires (19/12/2026) — prochaine étape

Après ces corrections, la découverte devrait tenir dans le budget de 60 minutes avec 1 seul shard (le job discover-universe). Si ce n'est toujours pas le cas, envisager le sharding par EXCHANGES (et non par prix) : 23 places → 12 groupes de 2 places par shard, chaque titre appartient à une seule place donc zéro doublon. Le sharding par prix est déconseillé (bornes 5,00 € / 15,00 € piégeuses, subdivisions multiples).