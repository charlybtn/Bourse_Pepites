[README.md](https://github.com/user-attachments/files/35937562/README.md)
# Bourse Pépites

Scanner indicatif d'actions européennes et tableau de bord PWA. Le programme ne passe aucun ordre et ne garantit aucun rendement.

## Fichiers à conserver

- `agents_bourse.py` : scanner principal (seul fichier scanner à exécuter).
- `suivi.py` : enregistre chaque alerte Telegram envoyée dans le tableau de bord et actualise les cours. Le statut initial est « Achat ».
- `suivi.json` : données des alertes suivies. Une nouvelle alerte est ajoutée sans effacer l'historique des précédentes.
- `memoire_alertes.json` : mémoire anti-répétition des alertes.
- `etat_scan_progression.json` : univers et curseur de reprise du scan.
- `derniere_execution.json` : télémétrie de la dernière exécution.
- `index.html`, `manifest.json`, `icon-192.png`, `icon-512.png` : tableau de bord PWA.
- `requirements.txt` : dépendances Python.
- `.github/workflows/bourse-pepites.yml` : automatisation GitHub Actions.

Le fichier `cache_bourse.sqlite3` est créé automatiquement. Il ne faut pas le committer : GitHub Actions le restaure et le sauvegarde via `actions/cache`. Les données de marché mises en cache expirent au bout de 3 heures maximum. Les filtres et scores sont recalculés à chaque passage.

## Configuration GitHub

Secrets à créer dans Settings → Secrets and variables → Actions :
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

`GITHUB_TOKEN` est fourni automatiquement par Actions. Le workflow a besoin de `contents: write` pour actualiser les fichiers JSON.

## Exécution locale

```bash
pip install -r requirements.txt
python agents_bourse.py --run-now --max-runtime 28
```

Pour une simulation sans écriture ni envoi : `python agents_bourse.py --run-now --dry-run`.

## Paramètres principaux

- Budget indicatif par position : 250 € (`BUDGET_PAR_TRADE`).
- Durée maximale : 28 minutes (`DUREE_MAX_MINUTES`).
- Cache : 3 heures maximum (`CACHE_TTL_HEURES`, plafonné à 3).
- Les titres en échec sont retentés ; un échec ne constitue pas une exclusion définitive.
- Une alerte envoyée est mémorisée pendant 30 jours à partir de son envoi. À l'expiration, son entrée anti-spam est supprimée et le titre peut être proposé de nouveau s'il satisfait toujours les critères.
- Le scanner traite au maximum 500 tickers par passage par défaut ; la progression est reprise au lancement suivant.
- Le tableau de bord permet de marquer une alerte « Non prise » ; ce choix ne bloque pas le scanner et n'efface pas son délai anti-spam.

Les probabilités sont des estimations statistiques fondées sur les historiques, pas des prédictions. Vérifier les cours, frais, liquidité, fiscalité et éligibilité PEA auprès du courtier avant toute décision.
