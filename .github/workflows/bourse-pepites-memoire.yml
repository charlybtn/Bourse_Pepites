
name: Bourse Pepites Memoire

on:
  workflow_dispatch:
    inputs:
      reset_universe:
        description: "Reconstruire l'univers et les files prioritaires/secondaires (à faire une fois après cette mise à jour)"
        required: false
        type: boolean
        default: false
  schedule:
    - cron: "0 */3 * * *"

permissions:
  contents: write
  actions: read

concurrency:
  group: bourse-pepites-memoire-${{ github.repository }}
  cancel-in-progress: false

jobs:
  collect:
    runs-on: ubuntu-latest
    timeout-minutes: 180

    steps:
      - name: Recuperer le depot
        uses: actions/checkout@v4

      - name: Restaurer le cache boursier
        uses: actions/cache@v4
        with:
          path: |
            cache_bourse.sqlite3
            cache_bourse.sqlite3-wal
            cache_bourse.sqlite3-shm
            yahoo_cooldown.json
          key: bourse-cache-${{ runner.os }}-${{ github.ref_name }}-${{ github.run_id }}-${{ github.run_attempt }}
          restore-keys: |
            bourse-cache-${{ runner.os }}-${{ github.ref_name }}-

      - name: Installer Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: requirements.txt

      - name: Installer les dependances
        run: pip install -r requirements.txt

      - name: Verifier le moteur HTTP Yahoo utilise par yfinance
        run: python -c "import yfinance, curl_cffi; print('yfinance', yfinance.__version__, '| curl_cffi disponible')"

      - name: Verifier le projet et les valeurs Yahoo autorisees
        run: pytest -q .github/workflows/tests

      - name: Collecter Yahoo, historiques, fondamentaux et actualites
        run: |
          args=()
          if [ "$RESET_UNIVERSE" = "true" ]; then
            args+=(--reset-universe)
          fi
          python collect_market_data.py --output-dir pipeline_data --max-runtime 170 "${args[@]}"
        env:
          RESET_UNIVERSE: ${{ inputs.reset_universe || 'false' }}
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          GITHUB_REPOSITORY: ${{ github.repository }}
          CACHE_TTL_HEURES: "48"
          DUREE_MAX_MINUTES: "170"
          SCREENER_WORKERS: "1"
          TAILLE_LOT_TELECHARGEMENT: "20"
          PRIX_MIN: "1"
          PRIX_MAX: "250"
          CAPITALISATION_MIN_EUR: "20000000"
          SPREAD_MAX_PCT: "2.0"
          SEANCES_AVEC_VOLUME_MIN: "0.90"
          PRE_FILTRE_VALEUR_JOUR_MIN: "25000"
          VALEUR_JOUR_MIN: "25000"

      - name: Sauvegarder le cache boursier meme en cas d'interruption
        if: always()
        uses: actions/cache/save@v4
        with:
          path: |
            cache_bourse.sqlite3
            cache_bourse.sqlite3-wal
            cache_bourse.sqlite3-shm
            yahoo_cooldown.json
          key: bourse-cache-${{ runner.os }}-${{ github.ref_name }}-${{ github.run_id }}-${{ github.run_attempt }}

      - name: Verifier la separation des historiques prioritaires et secondaires
        if: always() && hashFiles('pipeline_data/manifest.json') != ''
        run: |
          python - <<'PY'
          import json
          from pathlib import Path

          root = Path("pipeline_data")
          manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
          primary = list((root / "histories").glob("*.csv.gz"))
          secondary = list((root / "histories_secondary").glob("*.csv.gz"))
          assert len(primary) == int(manifest.get("histories_available", -1)), "Comptage des historiques prioritaires incohérent"
          assert len(secondary) == int(manifest.get("secondary_histories_available", -1)), "Comptage des historiques secondaires incohérent"
          print({
              "phase": manifest.get("collection_phase"),
              "prioritaires": len(primary),
              "secondaires_en_reserve": len(secondary),
              "collecte_prioritaire_terminee": manifest.get("primary_collection_complete"),
          })
          PY

      - name: Publier les donnees prioritaires et la reserve, meme en cas d'echec partiel
        if: always() && hashFiles('pipeline_data/manifest.json') != ''
        uses: actions/upload-artifact@v4
        with:
          name: bourse-pepites-market-data
          path: pipeline_data/
          if-no-files-found: error
          retention-days: 7
