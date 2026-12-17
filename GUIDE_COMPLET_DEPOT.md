Guide complet du dépôt Bourse Pépites
Ce guide décrit les éléments présents dans l’archive Bourse_Pepites-main (11).zip et explique leur rôle. Les fichiers de données évoluent à chaque exécution ; les exemples de contenu décrivent leur fonction, pas des valeurs permanentes.
1. Vue d’ensemble
Le projet est organisé autour de deux workflows. Le run 1 découvre et préfiltre les titres, récupère les historiques et données complémentaires, actualise la mémoire SQLite et publie un artefact. Le run 2 consomme cet artefact hors ligne, analyse les titres et produit les alertes et données de suivi. Le run 2 ne doit effectuer aucun appel Yahoo ni autre appel réseau de données de marché.
La base SQLite permanente est conservée sur les branches history-store-0 à history-store-11 (une par shard) et history-store-discovery (découverte). Le cache GitHub Actions et l’artefact pipeline_data/ sont des mécanismes temporaires ou complémentaires ; ils ne remplacent pas cette sauvegarde permanente.
2. Déclenchement et enchaînement
Le run 1 est déclenché manuellement avec workflow_dispatch ou par Cronjob.org. Aucun déclencheur schedule GitHub Actions n’est utilisé. La cadence visée est de trois heures.
Le run 1 peut durer jusqu’à 170 minutes ; le job GitHub dispose de 180 minutes.
À la fin du run 1, le workflow du run 2 est déclenché automatiquement par workflow_run, même si la collecte est partielle, à condition qu’un artefact exploitable existe.
Le run 2 utilise le contenu de l’artefact et possède une limite de calcul de 300 minutes. Le job GitHub dispose d’une marge technique supplémentaire.
3. Paramètres fonctionnels à préserver
Paramètre
Valeur
Prix minimum
1 €
Prix maximum
250 €
Valeur quotidienne minimale
5 000 €
Capitalisation minimale
20 M€
Spread maximal
2 % (inconnu = vérification)
Régularité du volume
90 % sur 60 séances
Historique initial
2 ans
Recouvrement incrémental
environ 5 séances
Mémoire poubelle
30 jours
TTL fondamentaux/actualités
48 heures
Rafraîchissement cible
3 heures
Pause minimale Yahoo
5 secondes
Taux de prélèvements
19 %
Simulations Monte-Carlo
5 000
L’ISIN est facultatif : un titre est retenu même sans ISIN. En cas d’ISIN absent ou inconnu, les sources complémentaires restent consultées ; la déduplication par ISIN ne s’applique que lorsque l’ISIN est connu. Les critères du funnel final et les règles ATR ne doivent pas être assouplis.
4. Description détaillée de chaque élément de l’archive
.github/
Répertoire de configuration GitHub. Il contient les workflows exécutés par GitHub Actions et leurs tests.
.github/workflows/
Répertoire des workflows YAML. Il décrit les déclencheurs, permissions, environnements, dépendances, commandes, durées maximales et sauvegardes.
.github/workflows/bourse-pepites-memoire.yml
Workflow du run 1. Il récupère le dépôt, restaure le cache Actions et la base permanente, installe Python et les dépendances, exécute les tests, lance collect_market_data.py, sauvegarde SQLite puis publie l’artefact bourse-pepites-market-data. Les paramètres importants incluent DUREE_MAX_MINUTES=170, le seuil de 5 000 €, la cadence Yahoo prudente, et le rafraîchissement incrémental. Son déclencheur externe reste manuel ou Cronjob.org.
.github/workflows/bourse-pepites.yml
Workflow du run 2. Il récupère l’artefact du run mémoire, vérifie le manifeste et les historiques, installe les dépendances et exécute agents_bourse.py en mode hors ligne. Il sauvegarde ensuite les fichiers de suivi et les états. Le scanner est limité à 300 minutes ; le job a une marge de temps pour les étapes GitHub Actions autour du scan.
.github/workflows/tests/
Répertoire des tests automatisés du dépôt. Les tests contrôlent des invariants de configuration et certains comportements attendus. Les tests statiques ne remplacent pas les tests réseau réels ni une exécution complète sur GitHub Actions.
.github/workflows/tests/test_scanner_static.py
Suite de tests du projet. Elle couvre notamment les seuils de préfiltrage, la validation ISIN, la mémoire poubelle, les historiques incrémentaux, le mode hors ligne, les workflows, la sauvegarde permanente et le graphique. Elle a été complétée pour vérifier la reprise de a_verifier, le traitement des spreads inconnus, la subdivision des pages Yahoo répétées, le cache négatif des actualités, le temps maximal du run 2 et l’utilisation de la probabilité Monte-Carlo dans le tableau de bord.
NOTES_CORRECTIONS.md
Mémo des décisions de configuration et de déploiement : seuils, sources de données, historique, stockage permanent, cadence et précautions de mise en service. Il sert de référence synthétique aux prochaines modifications.
RAPPORT_CORRECTIONS.md
Historique des corrections réalisées. Il doit distinguer les changements effectivement appliqués des contrôles restant à effectuer en conditions réelles.
README.md
Documentation d’entrée du dépôt. Elle présente l’objectif du screener, les deux workflows, les paramètres, les sources, le stockage, le tableau de bord, les limites et les étapes de première mise en service.
GUIDE_COMPLET_DEPOT.md
Le présent document. Il décrit le rôle de chaque élément de l’archive, l’organisation des données et les relations entre les composants.
agents_bourse.py
Moteur central du scanner. Il contient la configuration, les connexions SQLite, les historiques, les caches, la mémoire poubelle, les registres ISIN, le préfiltrage, les indicateurs, les calculs fondamentaux et techniques, les simulations Monte-Carlo, le scoring, les règles de sélection, les alertes et le mode hors ligne du run 2. C’est le fichier qui porte le plus de logique métier. Les seuils finaux et les règles ATR doivent y rester inchangés.
collect_market_data.py
Collecteur du run 1. Il charge l’univers et les files de reprise, télécharge ou met à jour les historiques, récupère les actualités, enrichit les métadonnées, enregistre les données dans SQLite et crée pipeline_data/ avec les historiques, les métadonnées et le manifeste. Les actualités sont facultatives : une panne Yahoo ou GDELT ne doit pas bloquer la collecte des cours. Les réponses d’actualité vides sont mises en cache pour éviter de répéter les mêmes requêtes à chaque run.
derniere_execution.json
État de télémétrie de la dernière exécution : date, durée, nombre de candidats, historiques, titres analysés, alertes, motifs de rejet et paramètres de diagnostic. Il sert à comprendre les résultats d’un run sans parcourir tout le journal GitHub Actions.
etat_scan_progression.json
État persistant de l’univers et de la progression : candidats, curseurs, reprises, titres à vérifier, éventuelles réserves et diagnostics du screener. Il permet de poursuivre la collecte au run suivant. Les titres a_verifier restent dans une file indépendante des reprises d’historiques. Jusqu’à 500 sont contrôlés par cycle. Les inconnus sont déplacés en fin de file; les rejets confirmés sont mis en quarantaine et les titres admissibles sont ajoutés à candidats.
.gitignore
Fichier de règles d’exclusion Git. Il évite d’ajouter au dépôt les fichiers locaux ou temporaires qui ne doivent pas être versionnés. Dans l’archive initiale, il était nommé gitignore, sans point ; il a été renommé correctement en .gitignore.
icon-192.png
Icône carrée de 192 pixels utilisée par la Progressive Web App, notamment pour certains contextes d’installation sur mobile.
icon-512.png
Icône carrée de 512 pixels utilisée pour les installations PWA et les contextes nécessitant une image de plus grande résolution.
index.html
Interface web du tableau de bord. Elle lit suivi.json, affiche les alertes et les positions, calcule les gains/pertes estimés et permet de modifier localement les informations de suivi. Le graphique présente le cours réel en blanc et une trajectoire vers l’objectif. La couleur de la trajectoire est maintenant calculée à partir de p_win, la probabilité de réussite produite par les simulations Monte-Carlo : vert à partir de 50 %, rouge en dessous. Ce seuil est uniquement un indicateur visuel et ne modifie pas le funnel de sélection.
manifest.json
Manifeste PWA : nom de l’application, nom court, description, page de démarrage, mode d’affichage, couleurs et icônes. Il permet au navigateur de proposer l’installation du tableau de bord comme application web.
market_data_sources.py
Sources complémentaires. Le module interroge Aandelenpagina pour rechercher des ISIN ou des informations descriptives et utilise GDELT DOC 2.0 comme source secondaire d’actualités. Il valide les ISIN et tente de vérifier la correspondance ticker/place. Les sources complémentaires ne doivent pas transformer une absence de réponse en preuve d’absence d’ISIN. Yahoo reste la source principale des historiques de marché.
memoire_alertes.json
Mémoire anti-répétition des alertes. Elle conserve les identifiants de titres et les dates d’alertes déjà émises afin de limiter les notifications répétées.
memoire_poubelle/
Répertoire documentaire de la mémoire poubelle. La quarantaine active n’est pas un ensemble de fichiers dans ce répertoire : elle est stockée dans la table SQLite trash_memory.
memoire_poubelle/README.md
Explique le fonctionnement de la quarantaine des rejets déterministes des premiers préfiltres. Les titres rejetés sont ignorés pendant 30 jours puis redeviennent éligibles. Une donnée inconnue ou indisponible ne doit pas être mise en quarantaine.
memoire_rejets_24h.json
Mémoire de rejets du scanner final, avec une durée courte de 24 heures. Elle est distincte de trash_memory, qui concerne les rejets des premiers préfiltres et dure 30 jours. Il ne faut pas confondre les deux mécanismes.
persist_history.py
Outil de sauvegarde permanente de la base SQLite. La commande restore restaure le dernier snapshot de la branche du shard (history-store-<N>) ou history-store-discovery. La commande save effectue les contrôles, prépare la compression et publie le snapshot. Le cache Actions est secondaire : la branche dédiée constitue la conservation durable prévue par le projet.
requirements.txt
Liste des dépendances Python nécessaires au projet, notamment yfinance, pandas, numpy, requests et pytest. Elle est utilisée par pip install -r requirements.txt dans les workflows et en installation locale.
suivi.json
Données lues par le tableau de bord. Le fichier contient les alertes et les positions suivies, ainsi que les dates de mise à jour. Il est mis à jour par le moteur de suivi et publié dans le dépôt.
suivi.py
Moteur de suivi des positions. Il met à jour les cours de suivi à partir des données locales/offline dans le workflow run 2, calcule l’évolution des positions et enregistre les résultats dans suivi.json. Le run 2 doit conserver l’option interdisant les appels Yahoo.
5. Données générées à l’exécution qui ne sont pas des fichiers source de l’archive
cache_bourse.sqlite3
Base de données locale créée ou restaurée pendant le run 1. Elle contient les historiques, les données fondamentales, les actualités, l’appartenance à l’univers, les ISIN et la mémoire poubelle. Elle est sauvegardée sur history-store-<N>. Elle n’est pas incluse comme base vivante dans le dépôt source.
pipeline_data/
Répertoire d’export généré par le run 1. Il contient notamment histories/, metadata.json et manifest.json. L’artefact bourse-pepites-market-data est transmis au run 2 et possède une rétention temporaire de sept jours.
yahoo_cooldown.json
État temporaire du coupe-circuit Yahoo, utilisé pour éviter de relancer des appels lorsque Yahoo limite ou refuse les requêtes. Il est conservé dans le cache Actions.
6. Chaîne de traitement des données
Le workflow mémoire restaure SQLite depuis history-store-<N> (collecte) ou history-store-discovery (découverte).
Le collecteur charge l’état de progression et les files de reprise.
Le screener découvre les titres et applique les préfiltres : prix, valeur échangée, capitalisation, spread, ISIN et déduplication. Les valeurs inconnues vont en vérification, pas dans la mémoire poubelle.
Les rejets déterministes sont conservés 30 jours dans trash_memory.
Les titres retenus obtiennent un historique initial de deux ans, puis des mises à jour incrémentales avec recouvrement.
Le collecteur exporte les historiques prioritaires et leur manifeste.
La base SQLite est sauvegardée sur history-store-<N> ou history-store-discovery.
Le run 2 récupère l’artefact, analyse les historiques hors ligne et applique le funnel existant, sans modifier les règles ATR.
Le tableau de bord lit suivi.json et affiche les résultats.
7. Corrections techniques intégrées dans cette version
Les titres de a_verifier sont conservés dans une file indépendante et vérifiés par lots de 2 000 maximum par shard, dans la limite du temps disponible (--max-runtime); ils ne sont pas filtrés contre la seule liste des candidats déjà validés.
Un spread indisponible conduit à la vérification, pas à l’acceptation automatique.
Une page Yahoo répétée entraîne une subdivision de la tranche de prix pour continuer la découverte ; si la tranche devient trop étroite sans pagination complète, l’univers est signalé incomplet.
Les réponses GDELT vides ou en erreur sont mises en cache via le cache d’actualités SQLite.
Le scanner run 2 utilise une limite de 300 minutes.
La trajectoire du tableau de bord se base sur la probabilité Monte-Carlo et le cours réel est toujours blanc.
Le fichier Git ignore est désormais nommé .gitignore.
8. Vérifications et limites
Les contrôles exécutés sur cette version : compilation des scripts Python, lecture des deux workflows YAML et tests automatisés. Les tests automatisés affichent 51 réussites et 1 test ignoré. Cela ne prouve pas à lui seul que Yahoo, GDELT, Aandelenpagina ou GitHub Actions fonctionneront sans incident lors de la prochaine exécution réelle. Une validation en conditions réelles reste nécessaire.

Lancement et paramètres réellement présents dans les workflows

Run 1 (workflow_dispatch, entrée reset_universe) : tests bloquants, discover-universe (--max-runtime 60, timeout 90 min), collect (12 shards, --max-runtime 170, timeout 185 min, YAHOO_INTERVALLE_MIN_SECONDES=2, YAHOO_MAX_WORKERS=2, TAILLE_LOT_TELECHARGEMENT=25, VERIFICATION_MAX_PAR_RUN=2000), merge. Run 2 (workflow_run ou workflow_dispatch, entrée facultative memory_run_id pour choisir le run mémoire source ; sans valeur, le dernier run mémoire terminé est utilisé et affiché dans les logs).
