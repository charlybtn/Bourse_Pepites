Mémoire poubelle
Les rejets déterministes des premiers préfiltres sont conservés dans la table SQLite trash_memory de cache_bourse.sqlite3 pendant 30 jours.
Un titre rejeté est ignoré lors des reconstructions d'univers suivantes tant que expires_at est dans le futur.
À expiration, la ligne est supprimée et le titre redevient éligible à l'évaluation.
Une donnée absente ou non vérifiable n'est pas mise en quarantaine : elle reste dans la file a_verifier.
Cette mémoire est sauvegardée avec la base SQLite sur la branche GitHub history-store.