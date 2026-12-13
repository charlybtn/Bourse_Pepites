Rapport des corrections — archive Bourse Pépites
Fichiers modifiés
agents_bourse.py : séparation de la file a_verifier et des reprises d’historiques, traitement strict du spread inconnu et pagination Yahoo avec subdivision des tranches répétées.
collect_market_data.py : cache négatif des actualités GDELT vides ou indisponibles.
.github/workflows/bourse-pepites.yml : limite effective du scanner à 300 minutes et marge de temps du job.
index.html : couleur de la courbe réelle fixée au blanc ; faisabilité de la trajectoire basée sur p_win issu des simulations Monte-Carlo.
.github/workflows/tests/test_scanner_static.py : tests ajustés et complétés pour les corrections.
README.md : documentation mise à jour sur le run 2 et le graphique.
NOTES_CORRECTIONS.md : décisions et consignes de déploiement actualisées.
GUIDE_COMPLET_DEPOT.md : nouveau guide détaillant les fichiers et l’architecture.
.gitignore : fichier corrigé par renommage depuis gitignore.
Comportements corrigés
Les titres de a_verifier restent dans une file indépendante; ils sont vérifiés par lots limités et promus dans la file primaire uniquement lorsque tous les critères requis sont confirmés.
Un spread inconnu est envoyé en vérification au lieu de passer le filtre.
Une pagination Yahoo répétée déclenche une subdivision de la tranche de prix. Si la tranche est devenue trop étroite et reste répétée, le screener signale que l’univers est incomplet plutôt que de déclarer un résultat complet.
Les réponses GDELT vides ou en erreur sont enregistrées dans le cache SQLite des actualités.
La limite du scanner run 2 est alignée sur 300 minutes.
Le graphique du tableau de bord utilise la probabilité Monte-Carlo p_win pour le voyant de faisabilité, sans modifier le funnel de sélection.
La courbe du cours réel est explicitement blanche, indépendamment du thème du navigateur.
Règles métier préservées
Le seuil de valeur quotidienne reste à 5 000 €, la plage de prix reste 1 à 250 €, la capitalisation minimale reste 20 M€, le spread maximal reste 2 %, l’ISIN demeure obligatoire après vérification, l’historique initial reste de deux ans et la mémoire poubelle reste de 30 jours. Les règles ATR et le funnel final de sélection n’ont pas été modifiés intentionnellement.
Tests exécutés
python -m py_compile sur les scripts Python du dépôt : réussi.
Chargement YAML des deux workflows : réussi.
pytest -q .github/workflows/tests : 51 réussis, 2 ignorés (yfinance absent de cet environnement local pour les tests qui l’importent).
Contrôles restant à effectuer sur GitHub
Les tests locaux ne remplacent pas une exécution GitHub Actions. Après copie des fichiers, vérifier le premier run mémoire, la sauvegarde history-store, la complétude du manifeste, le volume de titres repris depuis a_verifier, puis le démarrage du run 2 en mode offline. Les accès réels aux API Yahoo, GDELT et Aandelenpagina ne sont pas validés par les tests statiques.
Correction du problème de volume de titres
Cause identifiée : load_scan_universe() chargeait a_verifier, mais fusionnait les symboles dans a_reessayer; collect_market_data.py filtrait ensuite cette liste pour ne conserver que les symboles déjà présents dans candidats. Les 19 431 titres inconnus disparaissaient donc de la reprise.
La file de vérification est maintenant indépendante, persistante et traitée par tranches de 500 symboles par run. Les symboles inconnus restent en attente; ils ne sont pas assimilés à des rejets ni envoyés directement au téléchargement des cours.
Les titres promus après validation de tous les pré-filtres sont ajoutés à la fin de la file primaire et reçoivent leur historique initial de deux ans, puis des mises à jour incrémentales.
universe_membership n'est plus effacée à chaque exécution. Les anciennes lignes passent en statut archived; les candidats actifs, les titres à vérifier et les rejets sont enregistrés avec leur statut respectif. L'export cumulatif ne retient que les historiques primaires.
Une page Yahoo répétée entraîne une subdivision de la tranche de prix; si la répétition persiste sur une tranche minimale, le screener signale un univers incomplet au lieu de déclarer la collecte complète.
Le spread inconnu reste à vérifier et ne peut pas faire passer un titre.