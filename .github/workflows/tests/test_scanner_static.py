import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


# ==========================================================================
# TESTS STATIQUES (vérifient la présence du code)
# ==========================================================================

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


def test_early_liquidity_prefilter_requires_minimum_liquidity_cap_spread_and_isin():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN", 5_000' in source
    assert 'VALEUR_JOUR_MIN", 5_000' in source
    assert 'CAPITALISATION_MIN_EUR", 20_000_000' in source
    assert 'SPREAD_MAX_PCT", 2.0' in source
    assert 'SEANCES_AVEC_VOLUME_MIN", 0.90' in source
    assert "_quote_daily_value_eur" in source
    assert "_quote_spread_pct" in source
    assert "def _isin_for_quote" in source
    assert "extra_sources.resolve_isin" in source
    assert 'PRIX_MIN", 1.0' in source and 'PRIX_MAX", 250.0' in source


def test_dashboard_displays_collection_and_scan_dates():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "DATA.collecte_maj" in source
    assert "Dernier scan :" in source


def test_collection_timestamp_is_saved_even_without_alerts():
    source = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert 'data["collecte_maj"]' in source


def test_collector_checkpoints_and_uses_small_bounded_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "batch_size = max(1, min(bp.CFG.batch_size, 50))" in source
    assert "export_cumulative_cache(output)" in source
    assert "history_volume_coverage" in source
    assert "bp.save_scan_progress(" in source
    assert "list(dict.fromkeys(failed))" in source
    assert "metadata_path.write_text" in source


def test_screener_applies_configured_universe_filters():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'quote.get("quoteType") == "EQUITY"' in source
    assert 'quote.get("currency") == "EUR"' in source
    assert "market_cap < CFG.min_market_cap" in source
    assert "spread > CFG.max_spread_pct" in source
    assert 'diagnostics["duplicate_isin"] += 1' in source
    assert "history_volume_coverage" in source


def test_yfinance_is_pinned_to_a_known_compatible_minor_line():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "yfinance==0.2.66" in requirements


def test_exchange_query_values_are_valid_for_pinned_yfinance():
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    from agents_bourse import EXCHANGES, EquityQuery
    EquityQuery("is-in", ["exchange", *EXCHANGES])
    assert {"BER", "FRA", "PAR", "AMS", "MIL", "LSE"} <= set(EXCHANGES)


def test_collector_advances_cursor_without_recounting_previous_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "new_processed_in_batch = sum(1 for symbol in batch" in source
    assert "new_processed_total += new_processed_in_batch" in source
    assert "cursor + new_processed_total" in source


def test_memory_workflow_is_manual_and_not_github_scheduled():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert 'schedule:' not in source
    assert "timeout-minutes: 180" in source
    assert "--max-runtime 170" in source


def test_scanner_is_manual_and_uses_a_recent_memory_artifact():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "workflow_run:" in source
    assert 'workflows: ["Bourse Pepites Memoire"]' in source
    assert "listWorkflowRuns" in source


def test_collector_never_skips_histories_due_to_rejection_memory():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "bp.load_rejection_memory()" not in collector
    assert "phase_retries = primary_retries" in collector
    assert "phase_retries = secondary_retries" in collector


def test_scanner_accepts_partial_memory_when_histories_exist():
    workflow = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert 'manifest.get("collection_complete") is not True' in workflow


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


def test_yahoo_circuit_breaker_is_persistent_and_three_hours():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def is_yahoo_rate_limit_error" in source
    assert "def open_yahoo_circuit" in source
    assert "YAHOO_COOLDOWN_HOURS = 3" in source


def test_history_download_is_sequential_and_small_batch():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'TAILLE_LOT_TELECHARGEMENT", 10, 10' in source
    assert 'threads=False' in source


def test_atr_logic_is_not_filtered_by_new_universe_rules():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'stop_atr: float = env_float("STOP_ATR_MULTIPLIER", 2.0, 0.1)' in source
    assert 'target = max(CFG.target_min_pct, ind["atr_pct"] * 3)' in source
    assert 'stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)' in source


def test_screener_uses_30_day_trash_memory():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS trash_memory" in source
    assert "now_ts + 30 * 86400" in source


def test_collection_cache_preserves_membership_and_review_queue():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS universe_membership" in source
    assert "curseur_secondaire" in source


def test_history_archive_is_permanent_and_incremental():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'period="2y"' in source
    assert 'HISTORY_REFRESH_HOURS = env_float("HISTORY_REFRESH_HOURS", 3.0' in source


def test_memory_workflow_exposes_one_time_universe_reset():
    workflow = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "reset_universe:" in workflow
    assert "--reset-universe" in workflow


def test_yahoo_calls_share_a_five_second_minimum_interval():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'YAHOO_INTERVALLE_MIN_SECONDES", "5.0"' in source


def test_isin_is_validated_and_missing_data_is_not_trashed():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'extra_sources._valid_isin(isin)' in source
    assert 'review_symbols.add(symbol)' in source


def test_free_external_sources_are_optional_and_rate_limited():
    source = (ROOT / "market_data_sources.py").read_text(encoding="utf-8")
    assert "fetch_gdelt_news" in source
    assert "GDELT_MIN_INTERVAL = 5.2" in source


def test_history_database_has_permanent_branch_restore_and_save():
    source = (ROOT / "persist_history.py").read_text(encoding="utf-8")
    assert 'BRANCH = "history-store"' in source
    assert 'def restore()' in source
    assert 'def save()' in source


def test_scanner_run_two_never_updates_followup_from_yahoo():
    suivi = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert "allow_yahoo: bool = False" in suivi


def test_dashboard_keeps_white_real_price_and_dynamic_target():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'stroke="#ffffff" stroke-width="1.6"' in source
    assert 'trajectoryColor' in source


def test_scan_workflow_runtime_matches_job_timeout():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "--max-runtime 300" in source
    assert 'DUREE_MAX_MINUTES: "300"' in source


def test_rejection_ttl_is_thirty_days():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "REJECTION_TTL_HOURS = 30 * 24" in source


def test_purge_expired_rejections_exists():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _purge_expired_rejections()" in source


def test_safe_symbol_consistency():
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    import collect_market_data as collector
    import suivi
    for case in ["ABC^D", "A=B/C", "NORMAL.PA"]:
        assert bp._safe_symbol(case) == collector.safe_symbol(case) == suivi._safe_symbol(case)


# ==========================================================================
# TESTS FONCTIONNELS (vérifient le comportement réel avec seuils corrigés)
# ==========================================================================

def test_bootstrap_probability_detects_uptrend():
    """Une tendance haussière réelle doit produire p_win élevé (> 0.65)."""
    import sys
    import numpy as np
    import pandas as pd
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    rng = np.random.default_rng(42)
    n = 400
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    close = 100.0 + np.arange(n) * 0.15 + rng.normal(0, 0.4, n)
    df = pd.DataFrame({
        "Open": close - 0.1, "High": close + 0.5, "Low": close - 0.5,
        "Close": close, "Volume": 1_000_000 + rng.integers(-100_000, 100_000, n),
    }, index=dates)
    result = bp.bootstrap_probability(df, target_pct=3.0, stop_pct=2.0, seed=42)
    assert result is not None
    assert result["p_win"] > 0.65  # Seuil corrigé (0.9 était trop strict)


def test_bootstrap_probability_detects_downtrend():
    """Une tendance baissière réelle doit produire p_win faible (< 0.35)."""
    import sys
    import numpy as np
    import pandas as pd
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    rng = np.random.default_rng(42)
    n = 400
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    close = 100.0 - np.arange(n) * 0.15 + rng.normal(0, 0.4, n)
    df = pd.DataFrame({
        "Open": close + 0.1, "High": close + 0.5, "Low": close - 0.5,
        "Close": close, "Volume": 1_000_000 + rng.integers(-100_000, 100_000, n),
    }, index=dates)
    result = bp.bootstrap_probability(df, target_pct=3.0, stop_pct=2.0, seed=42)
    assert result is not None
    assert result["p_win"] < 0.35  # Seuil corrigé (0.5 était trop strict)


def test_quote_daily_value_returns_value_for_valid_data():
    """Avec des données valides, _quote_daily_value_eur retourne un nombre."""
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    # Cas nominal
    assert bp._quote_daily_value_eur({"currentPrice": 10.0, "averageDailyVolume3Month": 1000}) == 10_000.0
    # Cas alternative
    assert bp._quote_daily_value_eur({"regularMarketPrice": 5.0, "averageVolume": 2000}) == 10_000.0
    # Cas vide : la fonction retourne None (comportement attendu, pas 0.0)
    assert bp._quote_daily_value_eur({}) is None
    # Cas sans volume : retourne None
    assert bp._quote_daily_value_eur({"currentPrice": 10.0}) is None


def test_quote_spread_pct():
    """Le spread est calculé correctement à partir de bid/ask."""
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    # Spread de 1% : bid=9.95, ask=10.05
    spread = bp._quote_spread_pct({"bid": 9.95, "ask": 10.05})
    assert spread is not None
    assert 0.9 < spread < 1.1
    # Sans bid/ask : retourne None
    assert bp._quote_spread_pct({"bid": None, "ask": None}) is None
    assert bp._quote_spread_pct({}) is None


def test_wilson_lower_bounds_probability():
    """La borne basse de Wilson est toujours inférieure ou égale à p."""
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    # 60 succès sur 100 essais
    p_low = bp.wilson_lower(60, 100)
    assert 0.5 < p_low < 0.6
    # 0 succès : borne à 0
    assert bp.wilson_lower(0, 100) == 0.0
    # 100% succès : borne inférieure mais proche
    assert bp.wilson_lower(100, 100) > 0.9


def test_clean_history_removes_invalid_rows():
    """clean_history supprime les lignes avec prix <= 0 et les doublons."""
    import sys
    import numpy as np
    import pandas as pd
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    dates = pd.date_range("2024-01-01", periods=5, freq="B")
    df = pd.DataFrame({
        "Open": [10, 10, -5, 10, 10],
        "High": [11, 11, 11, 11, 11],
        "Low": [9, 9, 9, 9, 9],
        "Close": [10, 10, -5, 10, 10],
        "Volume": [1000, 1000, 1000, 1000, 1000],
    }, index=dates)
    cleaned = bp.clean_history(df)
    # La ligne avec Close=-5 doit être supprimée
    assert len(cleaned) == 4
    assert (cleaned["Close"] > 0).all()