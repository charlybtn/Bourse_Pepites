Notes de déploiement — mémoire en deux phases
Remplacer agents_bourse.py et collect_market_data.py.
Remplacer .github/workflows/bourse-pepites-memoire.yml et le fichier de tests associé.
Conserver .github/workflows/bourse-pepites.yml : il continue de lire uniquement pipeline_data/histories/. Les historiques secondaires ne sont pas transmis au scanner.
Ne pas supprimer cache_bourse.sqlite3 ni etat_scan_progression.json lors du premier déploiement si l'on souhaite préserver le cache. La nouvelle table universe_membership sera créée automatiquement.
Au premier lancement manuel après installation, cocher l'entrée Reconstruire l'univers et les files prioritaires/secondaires (reset_universe=true). Cela relance le screener et crée les deux files. Les exécutions planifiées suivantes reprennent automatiquement les curseurs.
Comportement attendu
Priorité absolue aux titres qui passent les préfiltres.
Aucun passage à la réserve tant qu'il reste des titres prioritaires à traiter ou à retenter.
Si la phase prioritaire finit avant les 170 minutes, la réserve démarre dans le même run.
Sinon, le run suivant reprend au bon curseur.
La réserve ne peut pas polluer le scanner : elle est exportée dans histories_secondary/, tandis que le scanner utilise exclusivement histories/.
Limites de validation
Les tests locaux valident la compilation, la structure des workflows, les états de progression et l'export SQLite. Le comportement réseau réel dépend toujours des réponses et quotas Yahoo Finance. Un test d'intégration GitHub Actions reste nécessaire après remplacement des fichiers.
