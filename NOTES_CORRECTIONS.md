Notes de corrections — Bourse Pépites
Déclenchement et collecte
Les deux workflows restent déclenchables manuellement (workflow_dispatch) et par cron uniquement.
Bourse Pepites Memoire : du lundi au vendredi à 06:00 UTC.
Bourse Pepites : du lundi au vendredi à 07:00 UTC.
Le scanner récupère le dernier artefact mémoire réussi, disponible et âgé de 8 heures maximum sur la branche choisie.
Le deuxième workflow vérifie le manifeste et les historiques avant de démarrer le scanner strictement hors ligne.
La collecte conserve des lots bornés et sauvegarde le curseur après chaque lot.
Le préfiltre de valeur échangée est fixé à 5 000 € par jour ; les liquidités inconnues sont conservées.
Cache et rejets
Cache SQLite commun : historiques, fondamentaux et actualités, avec TTL de 24 heures dans les workflows.
Les réponses fondamentales vides sont mises en cache.
Les rejets déterministes du scanner sont mémorisés 24 heures et ignorés lors de la collecte suivante.
Les erreurs Yahoo, les historiques manquants et les titres non traités par manque de temps restent des reprises et ne sont pas enregistrés comme rejets.
Analyse et suivi
Seuils de sélection conservés : probabilité minimale d'au moins 60 %, borne basse de 40 %, gain net minimal de 40 €.
Hypothèse de prélèvements alignée à 19 % dans le scanner et le tableau de bord.
Le suivi enregistre le niveau de stop et clôture le suivi lorsqu'il est atteint, comme pour l'objectif ou l'expiration de l'horizon.
L'écriture de suivi.json vérifie maintenant le code HTTP renvoyé par GitHub et journalise les échecs.
Lancer manuellement
Ouvrir le dépôt GitHub puis l'onglet Actions.
Sélectionner Bourse Pepites Memoire et cliquer sur Run workflow.
Après la réussite de la collecte, sélectionner Bourse Pepites et cliquer sur Run workflow.
Si l'artefact mémoire n'est pas disponible ou a plus de 8 heures, le scanner s'arrête volontairement.