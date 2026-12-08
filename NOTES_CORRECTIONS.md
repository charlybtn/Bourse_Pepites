Corrections Bourse Pepites
Collecte mémoire
Programmation GitHub Actions toutes les 4 heures, 7 jours sur 7 (`0 */4 * * *`, en UTC).
Univers de titres conservé jusqu'à 24 heures ; cache des historiques conservé avec son TTL de 24 heures.
Aucun historique périmé n'est utilisé en secours : une donnée expirée doit être retéléchargée ; si le téléchargement échoue, le titre reste en échec/reprise.
La liste des places du screener est limitée aux codes européens admis par `yfinance==0.2.66`.
Correction du curseur de collecte : il avance uniquement du nombre de nouveaux titres du lot courant, afin de ne pas sauter des candidats.
Les tests du projet sont exécutés avant chaque collecte mémoire.
Scanner
Déclenchement automatique après une collecte mémoire réussie.
Déclenchement manuel activé (`workflow_dispatch`) : bouton Run workflow dans GitHub Actions.
En manuel, récupération automatique du dernier artefact mémoire réussi, non expiré et âgé de 8 heures maximum, sur la branche sélectionnée.
En automatique, récupération de l'artefact du run mémoire exact qui a déclenché le scanner.
Contrôle de fraîcheur et d'intégrité de l'artefact avant l'analyse.
Le scanner reste strictement hors ligne : aucun appel Yahoo dans le deuxième workflow.
Lancer le scanner manuellement
Ouvrir le dépôt GitHub puis l'onglet Actions.
Sélectionner Bourse Pepites (et non Bourse Pepites Memoire).
Cliquer sur Run workflow.
Choisir la branche voulue puis confirmer Run workflow.
Le lancement manuel échoue volontairement si aucun artefact mémoire réussi, disponible et suffisamment récent n'existe. Dans ce cas, lancer d'abord Bourse Pepites Memoire.
