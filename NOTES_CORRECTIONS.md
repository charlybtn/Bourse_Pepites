Notes de déploiement (état actuel)
Fichiers modifiés par cette série de corrections : agents_bourse.py, collect_market_data.py, persist_history.py, merge_shards.py (nouveau), .github/workflows/bourse-pepites-memoire.yml, .github/workflows/bourse-pepites.yml, .github/workflows/tests/test_scanner_static.py, .github/workflows/tests/test_pipeline_robustness.py (nouveau), README.md, AGENTS.md, CHANGELOG.md, GUIDE_COMPLET_DEPOT.md.
Les fichiers d'état de progression actuels sont etat_scan_progression_shard0.json à etat_scan_progression_shard11.json (un par shard). Il n'existe plus de fichier etat_scan_progression.json unique.
Premier run après déploiement : lancer manuellement Bourse Pepites Memoire, avec reset_universe=true pour constituer une première génération d'univers commune. Les shards reconstruisent alors leur état à partir de cette génération ; l'historique SQLite permanent est conservé.
Résultat attendu dans le journal : une seule découverte (job discover-universe), puis pour chaque shard le nombre de titres prioritaires et à vérifier, les titres contrôlés, promus, rejetés de façon confirmée et en attente de délai.
Le run 2 utilise exactement les artefacts du run mémoire qui l'a déclenché et refuse un artefact absent, illisible ou sans historique.

---
Notes complémentaires (17/12/2026)

Nom historique : memoire_rejets_24h.json — le TTL réel est de 30 jours
(REJECTION_TTL_HOURS = 30 * 24). Le suffixe "_24h" est un vestige. Ne pas
renommer sans coordination (workflows, tests, dashboard).

TTL poubelle différencié : les raisons volatiles (prix_hors_plage,
spread_trop_eleve, liquidite_sous_seuil) sont désormais conservées 7 jours,
capitalisation_sous_seuil 14 jours, les raisons stables 30 jours
(instrument/devise non admissible, régularité volume). Voir
agents_bourse.TRASH_TTL_BY_REASON.

Vérification recommandée après déploiement : lancer pytest -q
.github/workflows/tests. Les nouveaux tests couvrent le TTL différencié, le
filtrage des bandes par CFG, et la copie locale de github_write.