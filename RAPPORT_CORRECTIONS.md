Rapport des corrections — Bourse Pépites
Corrections présentes dans les fichiers livrés
Cache et collecte
Création de la table SQLite news, utilisée par le collecteur pour mettre les actualités en cache avec le TTL commun.
Mise en cache des réponses fondamentales vides, afin d'éviter de répéter chaque jour une requête qui retourne {}.
Conservation du traitement par lots et des points de reprise.
Le seuil de préfiltre de liquidité est de 5 000 € de valeur échangée par jour. Une donnée de liquidité absente n'entraîne pas le rejet du titre.
Mémoire des rejets
Implémentation de memoire_rejets_24h.json, distincte de la mémoire anti-spam des alertes.
Les rejets déterministes (indicateurs indisponibles, score technique insuffisant, simulation non concluante, probabilité/borne basse insuffisante, filtre PEA actif ou gain net inférieur au minimum) sont enregistrés avec une expiration à 24 heures.
Le collecteur évite de retélécharger ces titres pendant la période d'exclusion et les conserve dans la file de reprise pour qu'ils redeviennent éligibles à expiration.
Les erreurs Yahoo, historiques manquants et échéances de temps ne sont pas mémorisés comme des rejets.
Suivi et tableau de bord
L'écriture de suivi.json vérifie la réponse HTTP de GitHub et journalise les échecs au lieu de les ignorer silencieusement.
Le prix de stop est enregistré pour chaque alerte et le suivi est clôturé si ce stop est atteint.
L'hypothèse de prélèvements du tableau de bord est alignée sur 19 %, comme dans le scanner. Le libellé indique qu'il s'agit d'une hypothèse de calcul.
Diagnostics et tests
Les principales voies de rejet du scanner alimentent des compteurs de diagnostic.
Les tests statiques couvrent le schéma SQLite, la mémoire des rejets, le seuil fiscal, le stop et la configuration effective des workflows.
Seuils conservés
Prix : 1 à 250 € ; actions ordinaires (EQUITY) ; devise EUR.
Préfiltre de valeur échangée : 5 000 €/jour ; liquidité inconnue conservée.
Score technique minimum : 50/100 par défaut.
5 000 trajectoires Monte-Carlo.
Probabilité minimale : 60 % ; borne basse minimale : 40 %.
Gain net minimum : 40 €.
Courtage : 0,35 % ; hypothèse de prélèvements : 19 %.
Vérifications effectuées
Compilation syntaxique des trois fichiers Python : réussie.
Suite de tests .github/workflows/tests : 20 réussis, 1 ignoré.
Les tests sont exécutés localement sur la copie fournie dans l'archive, sans appel réel à Yahoo Finance ni exécution GitHub Actions.
Limites
Aucun appel réel à Yahoo Finance ni exécution GitHub Actions n'a été effectué depuis cet environnement. Les changements ne peuvent donc pas garantir que Yahoo acceptera les requêtes depuis les runners GitHub, ni confirmer le succès d'un prochain run en production.
