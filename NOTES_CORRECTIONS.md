Fichiers à remplacer — correction des runs 38 et 78
Remplacer uniquement les fichiers suivants dans main :
agents_bourse.py
collect_market_data.py
.github/workflows/bourse-pepites.yml
.github/workflows/tests/test_scanner_static.py
etat_scan_progression.json
RAPPORT_CORRECTIONS.md
Le workflow bourse-pepites-memoire.yml n'a pas besoin d'être modifié pour ces causes précises : il bloquait sur le test défaillant, et ce test est corrigé dans le moteur et la suite de tests.
Ordre de déploiement
Copier les cinq fichiers fonctionnels et l'état de progression.
Copier le rapport si tu souhaites conserver le diagnostic dans le dépôt.
Ne pas activer reset_universe : le fichier d'état fourni restaure les 19 431 titres à vérifier.
Lancer manuellement Bourse Pepites Memoire.
Résultat attendu dans le journal
Le run doit afficher le nombre de titres présents dans a_verifier, puis les nombres contrôlés, promus, rejetés de façon confirmée et restant en attente. Les titres qui ne satisfont pas les critères restent en vérification ou sont rejetés uniquement lorsqu'un critère est effectivement confirmé.
Le run 2 vérifie l'artefact du run mémoire qui vient de finir. S'il existe et contient des historiques exploitables, le scan hors ligne démarre, même si la collecte mémoire a été partielle. S'il n'existe pas, le run 2 est ignoré proprement au lieu d'échouer sur un téléchargement impossible.