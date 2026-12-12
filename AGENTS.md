# Règles strictes du dépôt (AGENTS.md)

## 1. Architecture verrouillée
- `main.py` : point d'entrée uniquement.
- `fetcher.py` : récupération des données (ne pas modifier).
- `filters.py` : logique de filtrage et calculs.
- `notifier.py` : envoi des alertes.

## 2. Interdictions absolues
- NE JAMAIS modifier la structure des dossiers ou renommer un fichier.
- NE JAMAIS changer les noms ou paramètres des fonctions existantes.
- NE JAMAIS ajouter de nouvelle bibliothèque sans demande explicite.
- Modifier UNIQUEMENT la fonction demandée, sans réécrire le reste du fichier.

## 3. Convention technique
- Langage : Python 3.11+
- Format des données échangées entre fonctions : dictionnaire ou DataFrame pandas standard.
