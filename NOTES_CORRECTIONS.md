Notes de déploiement — version corrigée
Paramètres conservés
Prix : 1 à 250 €.
Valeur quotidienne minimale : 5 000 €.
Capitalisation minimale : 20 M€.
Spread maximal : 2 %. Un spread inconnu reste en vérification et ne vaut pas validation.
Volume : au moins 90 % des 60 dernières séances.
ISIN obligatoire après recherche complémentaire ; une identité non vérifiée reste en vérification.
Historique initial : deux ans ; mise à jour incrémentale avec recouvrement d’environ cinq séances.
Mémoire poubelle : 30 jours pour les rejets déterministes uniquement.
TTL fondamentaux et actualités : 48 heures ; il ne supprime pas les historiques permanents.
Rafraîchissement cible : trois heures ; appels Yahoo espacés d’au moins cinq secondes.
Run 1 : 170 minutes de collecte, job de 180 minutes. Run 2 : 300 minutes de scan, job de 330 minutes pour la marge technique.
Corrections appliquées
La file a_verifier est rechargée dans la file de reprise ; les titres qui échouent restent dans a_reessayer.
Un spread inconnu est envoyé en vérification et ne passe plus le préfiltre par défaut.
Les pages Yahoo répétées provoquent une subdivision récursive de la tranche de prix ; une tranche minimale toujours incomplète est signalée comme telle.
Les actualités GDELT vides ou indisponibles sont mises en cache via SQLite afin de ne pas répéter les mêmes appels à chaque run.
Le run 2 est limité à 300 minutes au niveau de la commande et de sa variable d’environnement.
Le graphique utilise la probabilité p_win issue des simulations Monte-Carlo (seuil visuel de 50 %) et la courbe réelle est blanche. Ce voyant ne change pas les critères d’alerte.
Le fichier gitignore a été renommé .gitignore.
Architecture et stockage
Yahoo reste la source prioritaire des cours. Aandelenpagina complète la recherche ISIN et les profils lorsque possible. GDELT complète les actualités. Les sources externes ne doivent pas bloquer le téléchargement des historiques. La base SQLite est restaurée et sauvegardée sur history-store via persist_history.py.
Le run 1 est déclenché manuellement ou par Cronjob.org ; aucun schedule GitHub Actions n’est ajouté. Le run 2 est déclenché automatiquement à la fin du run 1 et travaille hors ligne.
Mise en service
Après copie des fichiers dans main, vérifier les permissions Actions en lecture/écriture et lancer une première exécution manuelle du workflow mémoire avec reset_universe=true si la reconstruction de l’univers est souhaitée. Vérifier ensuite les logs de pagination, les compteurs a_verifier, les historiques exportés et le succès de la sauvegarde history-store.