import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

def test_scanner_parses():
    ast.parse((ROOT / "agents_bourse.py").read_text(encoding="utf-8"))

def test_manifest_keeps_both_pwa_icons():
    import json
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    paths = {item["src"] for item in manifest["icons"]}
    assert {"icon-192.png", "icon-512.png"} <= paths

def test_fundamental_cache_is_not_recursive():
    tree = ast.parse((ROOT / "agents_bourse.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "get_fundamental_info")
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "get_fundamental_info" for n in ast.walk(fn))


def test_tax_rate_defaults_to_19_percent():
    import ast
    tree = ast.parse((ROOT / "agents_bourse.py").read_text(encoding="utf-8"))
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'TAUX_PRELEVEMENTS", 0.19' in source


def test_second_run_has_offline_data_mode():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "--offline-data-dir" in source
    assert "Mode strictement offline" in source


def test_news_sentiment_changes_bootstrap_drift():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "news_daily_drift" in source
    assert 'news_score=news["score"]' in source


def test_early_liquidity_prefilter_is_separate_and_keeps_unknowns():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN", 5_000' in source
    assert "_quote_daily_value_eur" in source
    assert "unknown_liquidity += 1" in source
    assert "elif daily_value < CFG.prefilter_daily_value" in source
    # Le seuil utilisé dans le score technique est aligné sur le préfiltre.
    assert 'VALEUR_JOUR_MIN", 5_000' in source

def test_dashboard_displays_collection_and_scan_dates():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "DATA.collecte_maj" in source
    assert "Dernier scan :" in source

def test_collection_timestamp_is_saved_even_without_alerts():
    source = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert 'data["collecte_maj"]' in source


def test_collector_checkpoints_and_uses_bounded_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "batch_size = max(100, min(bp.CFG.batch_size * 20, 1000))" in source
    assert "bp.save_scan_progress(" in source
    assert "list(dict.fromkeys(failed))" in source
    assert "metadata_path.write_text" in source

def test_screener_applies_only_defensible_universe_filters():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'quote.get("quoteType") == "EQUITY"' in source
    assert 'currency == "EUR"' in source
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN", 5_000' in source
    assert 'PRIX_MIN", 1.0' in source and 'PRIX_MAX", 250.0' in source
    # Le préfiltre garde les liquidités inconnues : ne pas éliminer une pépite
    # uniquement parce que Yahoo ne renseigne pas le volume ou le prix moyen.
    assert "if daily_value is None:" in source
    assert "unknown_liquidity += 1" in source
    # Déduplication de l'univers sans imposer de capitalisation minimale.
    assert "symbols: set[str] = set()" in source
    assert "marketCap" not in source

def test_yfinance_is_pinned_to_a_known_compatible_minor_line():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "yfinance==0.2.66" in requirements


def test_exchange_query_values_are_valid_for_pinned_yfinance():
    # This instantiates the exact query that previously failed with "HAN".
    import sys
    import pytest

    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    from agents_bourse import EXCHANGES, EquityQuery

    EquityQuery("is-in", ["exchange", *EXCHANGES])
    assert {"BER", "FRA", "PAR", "AMS", "MIL", "LSE"} <= set(EXCHANGES)
    assert not ({"HAN", "EUX", "MAD", "ENX", "TLO", "DXE"} & set(EXCHANGES))


def test_collector_advances_cursor_without_recounting_previous_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    # Chaque checkpoint compte uniquement les nouveaux titres du lot courant,
    # puis ajoute ce résultat au cumul déjà traité dans les lots précédents.
    assert "new_processed_in_batch = sum(1 for symbol in batch" in source
    assert "new_processed_total += new_processed_in_batch" in source
    assert "cursor + new_processed_total" in source
    # L'ancien calcul recompte tous les lots précédents à chaque checkpoint.
    assert "sum(1 for symbol in processed_symbols" not in source


def test_memory_workflow_is_manual_and_weekday_cron():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert 'cron: "0 6 * * 1-5"' in source
    assert 'CACHE_TTL_HEURES: "24"' in source
    assert 'retention-days: 7' in source


def test_scanner_is_manual_and_uses_a_recent_memory_artifact():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "listWorkflowRuns" in source
    assert "maxAgeMs = 8 * 60 * 60 * 1000" in source
    assert "run_id: run.id" in source
    assert "Aucun historique fourni" in source


def test_rejection_memory_never_filters_history_collection():
    scanner = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "def load_rejection_memory()" in scanner
    assert "def save_rejection_memory(" in scanner
    assert "remember_rejection(rejected_this_run" in scanner
    assert "bp.load_rejection_memory()" not in collector
    assert "rejection_memory_skipped_24h" not in collector


def test_collector_processes_all_retries_and_exports_cumulative_sqlite_histories():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "retry_limit: int | None = None" in collector
    assert "retry_limit=None" in collector
    assert "min(200" not in collector
    assert 'SELECT payload FROM histories WHERE ticker = ?' in collector
    assert "ticker_status.json" in collector
    assert '"collection_complete": collection_complete' in collector


def test_scanner_refuses_incomplete_collection_manifest():
    workflow = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert 'manifest.get("collection_complete") is not True' in workflow
    assert "histories_available != universe_total" in workflow
    assert "pending != 0" in workflow


def test_memory_workflow_has_long_window_for_large_universe():
    workflow = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "timeout-minutes: 350" in workflow
    assert "--max-runtime 340" in workflow


def test_news_cache_table_exists_in_shared_sqlite_schema():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS news" in source


def test_empty_fundamentals_are_cached():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    fn = source.split("def get_fundamental_info", 1)[1].split("# ---", 1)[0]
    assert "if not info:" not in fn
    assert "json.dumps(info" in fn


def test_dashboard_tax_assumption_matches_scanner():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "REG.prelPct ?? 19" in source
    assert "17.2" not in source


def test_followup_persists_stop_and_checks_it():
    source = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert '"prix_stop": alerte.get("prix_stop")' in source
    assert 'statut="stop_atteint"' in source
    assert "response.status_code not in (200, 201)" in source
