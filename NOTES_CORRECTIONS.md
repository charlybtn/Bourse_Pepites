Notes de déploiement — version consolidée
Cette version remplace les anciennes files secondaires par une mémoire poubelle de 30 jours. Les titres rejetés par les premiers filtres ne sont plus téléchargés en historiques secondaires. Les données manquantes/ambiguës restent dans a_verifier, pas dans la poubelle.
Paramètres :
prix : 1 à 250 € ;
valeur quotidienne minimale : 5 000 € ;
capitalisation minimale : 20 M€ ;
spread maximal : 2 % ;
volume présent sur au moins 90 % des 60 dernières séances ;
ISIN obligatoire, recherché dans Yahoo puis dans l'API publique Aandelenpagina en cas d'absence.
L'historique initial couvre deux ans. Les mises à jour sont incrémentales, avec un recouvrement d'environ cinq séances et un rafraîchissement toutes les trois heures. Le TTL de 48 h ne supprime pas les historiques : il concerne les fondamentaux et les actualités.
La base SQLite est restaurée et publiée par persist_history.py sur la branche history-store. Elle est compressée, segmentée en fragments de 90 Mio et la publication est refusée au-delà de 500 Mio compressés. Le workflow requiert les permissions contents: write et le paramètre GitHub Actions « Read and write permissions ».
Yahoo reste la source principale. Aandelenpagina (API sans clé, 100 requêtes/minute/IP) complète l'ISIN et le profil d'entreprise lorsque nécessaire. GDELT complète les actualités manquantes et ses articles portent l'attribution GDELT. Aucun fournisseur de cours secondaire n'est appelé automatiquement : les options gratuites trouvées pour les historiques imposent désormais une clé, un CAPTCHA ou des conditions d'usage qui ne conviennent pas à une collecte automatisée sans configuration. Les appels complémentaires sont limités et mis en cache.
Le run 2 est déclenché à la fin du run 1 et reste strictement offline. L'actualisation du suivi utilise l'artefact hors ligne ou la base SQLite locale; elle ne fait pas d'appel Yahoo dans le workflow scanner.
Après remplacement des fichiers, lancer une première exécution manuelle du workflow mémoire avec reset_universe=true. Les exécutions suivantes sont déclenchées manuellement ou par Cronjob.org; aucun schedule GitHub Actions n'est ajouté.