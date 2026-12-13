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
    assert 'PRIX_MIN", 1.0' in source and 'PRIX_MAX", 250.0' in source
    assert "market_cap < CFG.min_market_cap" in source
    assert "spread > CFG.max_spread_pct" in source
    assert "diagnostics[\"duplicate_isin\"] += 1" in source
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
    assert not ({"HAN", "EUX", "MAD", "ENX", "TLO", "DXE"} & set(EXCHANGES))

def test_collector_advances_cursor_without_recounting_previous_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "new_processed_in_batch = sum(1 for symbol in batch" in source
    assert "new_processed_total += new_processed_in_batch" in source
    assert "cursor + new_processed_total" in source
    assert "sum(1 for symbol in processed_symbols" not in source

def test_memory_workflow_is_manual_and_not_github_scheduled():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert 'schedule:' not in source
    assert 'group: bourse-pepites-memoire-${{ github.repository }}' in source
    assert 'cancel-in-progress: false' in source
    assert 'CACHE_TTL_HEURES: "48"' in source
    assert 'retention-days: 7' in source
    assert "timeout-minutes: 180" in source
    assert "--max-runtime 170" in source

def test_scanner_is_manual_and_uses_a_recent_memory_artifact():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "workflow_run:" in source
    assert 'workflows: ["Bourse Pepites Memoire"]' in source
    assert "listWorkflowRuns" in source
    assert "maxAgeMs = 48 * 60 * 60 * 1000" in source
    assert "run_id: selectedRunId" in source
    assert 'latestRun.status === "completed"' in source
    assert "waitDeadline" in source
    assert "setTimeout(resolve, 30000)" in source
    assert "Aucun historique exploitable" in source
    assert "dt.timedelta(hours=48)" in source

def test_collector_never_skips_histories_due_to_rejection_memory():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "bp.load_rejection_memory()" not in collector
    assert "rejection_memory_skipped_24h" not in collector
    assert "phase_retries = primary_retries" in collector
    assert "phase_retries = secondary_retries" in collector
    assert "min(200" not in collector

def test_scanner_accepts_partial_memory_when_histories_exist():
    workflow = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert 'manifest.get("collection_complete") is not True' in workflow
    assert 'tickers_processed <= 0' in workflow
    assert 'histories_declared <= 0' in workflow
    assert 'latestRun.status === "completed"' in workflow

def test_memory_artifact_is_published_after_partial_collection():
    workflow = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "if: always() && hashFiles('pipeline_data/manifest.json') != ''" in workflow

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

def test_yahoo_circuit_breaker_is_persistent_and_three_hours():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def is_yahoo_rate_limit_error" in source
    assert "def open_yahoo_circuit" in source
    assert "YAHOO_COOLDOWN_HOURS = 3" in source
    assert "cooldown_until" in source
    assert "yahoo_cooldown.json" in source

def test_history_download_is_sequential_and_small_batch():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'TAILLE_LOT_TELECHARGEMENT", 10, 10' in source
    assert 'SCREENER_WORKERS", 6, 1' not in source
    assert 'YAHOO_MIN_INTERVAL_SECONDS' in source and 'wait_for_yahoo_request' in source
    assert 'threads=False' in source

def test_atr_logic_is_not_filtered_by_new_universe_rules():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'stop_atr: float = env_float("STOP_ATR_MULTIPLIER", 2.0, 0.1)' in source
    assert 'target = max(CFG.target_min_pct, ind["atr_pct"] * 3)' in source
    assert 'stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)' in source
    assert 'ATR_MAX' not in source and 'ATR_MIN' not in source

def test_screener_uses_30_day_trash_memory_and_does_not_download_rejected_histories():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS trash_memory" in source
    assert "now_ts + 30 * 86400" in source
    assert "_active_trash_tickers()" in source
    assert 'trash_updates[symbol] = ("liquidite_sous_seuil", "")' in source
    assert 'trash_updates[symbol] = ("isin_absent_confirme", "")' in source
    assert "unknown_isin" in source
    assert "secondary = []" in collector
    assert "state[\"candidats_secondaires\"] = []" in collector

def test_collection_cache_preserves_membership_and_review_queue():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS universe_membership" in source
    assert "curseur_secondaire" in source
    assert "a_reessayer_secondaire" in source
    assert "_set_universe_membership" in collector
    assert "UPDATE universe_membership SET tier='archived'" in collector
    assert "tier='review'" in collector
    assert 'DELETE FROM universe_membership' not in collector

def test_collector_finishes_primary_before_collecting_secondary():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert 'if cursor < len(primary) or primary_retries:' in source
    assert 'phase = "primary"' in source
    assert 'phase = "secondary"' in source
    assert 'phase_universe = secondary' in source
    assert 'phase == "secondary"' in source
    assert "Réserve : historique uniquement" in source
    assert '"scanner_uses_secondary": False' in source

def test_cumulative_artifact_separates_primary_and_secondary_histories():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    scanner_workflow = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert 'output / "histories"' in collector
    assert 'output / "histories_secondary"' in collector
    assert '"secondary_histories_available": secondary_histories' in collector
    assert 'root / "histories"' in scanner_workflow
    assert 'root / "histories_secondary"' not in scanner_workflow

def test_universe_state_survives_multiple_three_hour_runs():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'timedelta(days=30)' in source
    assert "Univers prioritaire terminé : collecte de la réserve en attente" in source
    assert "Univers prioritaire et réserve terminés : nouveau cycle" in source

def test_collector_switches_to_secondary_in_same_run_when_primary_finishes_early():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "if (\n        phase == \"primary\"" in source
    assert "Tous les titres prioritaires sont mémorisés : démarrage de la réserve" in source
    assert 'secondary_queue = list(dict.fromkeys(secondary_retries + secondary[secondary_cursor:]))' in source

def test_history_archive_is_permanent_and_incremental():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert 'period="2y"' in source
    assert 'HISTORY_REFRESH_HOURS = env_float("HISTORY_REFRESH_HOURS", 3.0' in source
    assert 'start=start_date' in source
    assert "history_storage" in collector
    assert '"history_archive_retention_days": None' in collector
    assert "SELECT ticker, payload FROM histories ORDER BY ticker" in collector

def test_memory_workflow_exposes_one_time_universe_reset():
    workflow = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "reset_universe:" in workflow
    assert "--reset-universe" in workflow
    assert 'parser.add_argument(\n        "--reset-universe", action="store_true"' in collector
    assert "load_scan_universe(force_reset=args.reset_universe)" in collector

def test_yahoo_calls_share_a_five_second_minimum_interval():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert 'YAHOO_INTERVALLE_MIN_SECONDES", "5.0"' in source
    assert "wait_for_yahoo_request(f\"screener" in source
    assert "wait_for_yahoo_request(f\"historiques {mode}" in source
    assert 'wait_for_yahoo_request(f"fondamentaux' in source
    assert 'wait_for_yahoo_request(f"actualités' in collector

def test_generic_news_errors_do_not_open_the_persistent_yahoo_circuit():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    fn = source.split("def fetch_news", 1)[1].split("\ndef ", 1)[0]
    assert "if bp.is_yahoo_rate_limit_error(exc):" in fn
    assert "YAHOO_CIRCUIT_OPEN = True" in fn
    assert "bp.YAHOO_CIRCUIT_OPEN = True" not in fn

def test_generic_fundamental_errors_do_not_open_the_yahoo_circuit():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    fn = source.split("fundamentals = bp.get_fundamental_info", 1)[1].split("news = fetch_news", 1)[0]
    assert "if bp.is_yahoo_rate_limit_error(exc):" in fn
    assert "bp.YAHOO_CIRCUIT_OPEN = True" not in fn

def test_empty_history_response_does_not_create_persistent_three_hour_cooldown():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    fn = source.split("def download_histories", 1)[1].split("def get_short_description", 1)[0]
    assert 'raw is None or raw.empty' in fn
    assert 'YAHOO_CIRCUIT_OPEN = True' in fn
    assert 'open_yahoo_circuit("réponse historique vide' not in fn

def test_isin_is_validated_and_missing_data_is_not_trashed():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'extra_sources._valid_isin(isin)' in source
    assert 'review_symbols.add(symbol)' in source
    assert 'diagnostics["unknown_isin"] += 1' in source
    assert 'diagnostics["confirmed_missing_isin"] += 1' in source

def test_free_external_sources_are_optional_and_rate_limited():
    source = (ROOT / "market_data_sources.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "AANDELENPAGINA_SEARCH_URL" in source
    assert "fetch_gdelt_news" in source
    assert "GDELT_MIN_INTERVAL = 5.2" in source
    assert "AANDELENPAGINA_MIN_INTERVAL = 0.62" in source
    assert "extra_sources.fetch_gdelt_news" in collector
    assert "fetch_aandelenpagina_profile" in source
    assert "extra_sources.fetch_aandelenpagina_profile" in collector

def test_history_database_has_permanent_branch_restore_and_save():
    source = (ROOT / "persist_history.py").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert 'BRANCH = "history-store"' in source
    assert 'def restore()' in source and 'def save()' in source
    assert '["git", "push"' in source
    assert "python persist_history.py restore" in workflow
    assert "python persist_history.py save" in workflow
    assert "contents: write" in workflow

def test_scanner_run_two_never_updates_followup_from_yahoo():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    suivi = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert "actualiser_suivi(offline_data_dir=OFFLINE_DATA_DIR" in source
    assert "offline_data_dir: Path | None = None" in suivi
    assert "allow_yahoo: bool = False" in suivi

def test_dashboard_keeps_white_real_price_and_adds_dynamic_target_curve():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'stroke="#ffffff" stroke-width="1.6"' in source
    assert 'trajectoryColor = reachable ? "var(--ok)" : "var(--ko)"' in source
    assert "Number(a.p_win)" in source
    assert "probability >= 0.5" in source
    assert "requiredDaily" not in source
    assert "targetPoints" in source

def test_scanner_workflow_branch_regex_is_valid_and_offline():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert 'context.ref.replace(/^refs\\\\/heads\\\\//, "")' not in source
    assert 'context.ref.replace(/^refs\\/heads\\//, "")' in source
    assert "--offline-data-dir pipeline_data" in source

def test_memory_workflow_uses_5000_euro_prefilter_and_two_year_delta_cache():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN: "5000"' in source
    assert 'VALEUR_JOUR_MIN: "5000"' in source
    assert 'HISTORY_REFRESH_HOURS: "3"' in source
    assert 'TAILLE_LOT_TELECHARGEMENT: "10"' in source
    assert 'YAHOO_INTERVALLE_MIN_SECONDES: "5"' in source
    assert 'VERIFICATION_MAX_PAR_RUN: "500"' in source

def test_aandelenpagina_isin_resolution_requires_unique_ticker_and_venue(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT))
    import market_data_sources as sources

    class Response:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"results": [
                {"key": "NL0000235190", "ticker": "AIR", "venue": "XPAR", "name": "Airbus SE"}
            ]}

    monkeypatch.setattr(sources.requests, "get", lambda *args, **kwargs: Response())
    monkeypatch.setattr(sources.time, "sleep", lambda *_: None)
    monkeypatch.setattr(sources.time, "monotonic", lambda: 1000.0)
    sources._last_reference_call = 0.0
    assert sources.resolve_isin("AIR.PA", "PAR", "Airbus SE") == ("NL0000235190", "aandelenpagina")

def test_aandelenpagina_ambiguous_result_is_not_confirmed_missing(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT))
    import market_data_sources as sources

    class Response:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"results": [
                {"key": "NL0000235190", "ticker": "AIR", "venue": "XPAR", "name": "Airbus SE"},
                {"key": "FR0000120321", "ticker": "AIR", "venue": "XPAR", "name": "Airbus SE"},
            ]}

    monkeypatch.setattr(sources.requests, "get", lambda *args, **kwargs: Response())
    monkeypatch.setattr(sources.time, "sleep", lambda *_: None)
    monkeypatch.setattr(sources.time, "monotonic", lambda: 1000.0)
    sources._last_reference_call = 0.0
    assert sources.resolve_isin("AIR.PA", "PAR", "Airbus SE") == (None, "ambiguous")

def test_review_verification_never_promotes_unknown_spread_or_unknown_isin():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "spread is None" in source
    assert "unresolved.append(symbol)" in source
    assert "referentiel_confirmed_missing" in source
    assert "promoted.append(symbol)" in source
    assert "bp._record_trash_many(rejected)" in source

def test_review_queue_is_rotated_so_unprocessed_symbols_are_not_starved():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "review_queue[review_limit:] + review_unresolved" in source

def test_screener_repeated_page_is_subdivided_and_marks_incomplete_at_minimum_band():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "_depth < 12" in source
    assert "_list_band(low, middle, _depth + 1)" in source
    assert "SCREENER_INCOMPLETE = True" in source

def test_review_verification_promotes_only_when_all_required_data_are_known(monkeypatch):
    import sys
    import time
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    import collect_market_data as collector

    valid = {
        "quoteType": "EQUITY", "currency": "EUR", "currentPrice": 10.0,
        "averageDailyVolume3Month": 1000, "marketCap": 30_000_000,
        "bid": 9.95, "ask": 10.05, "isin": "FR0000120271",
    }
    monkeypatch.setattr(bp, "_load_isin_memory", lambda: ({}, {}))
    monkeypatch.setattr(bp, "_active_trash_tickers", lambda: set())
    monkeypatch.setattr(bp, "get_fundamental_info", lambda _symbol: dict(valid))
    monkeypatch.setattr(bp, "_record_trash_many", lambda _entries: None)
    monkeypatch.setattr(bp, "_save_isin_many", lambda _entries: None)
    monkeypatch.setattr(bp, "_save_isin_lookup_many", lambda _entries: None)
    monkeypatch.setattr(bp, "DEADLINE", time.monotonic() + 60)
    monkeypatch.setattr(bp, "yahoo_circuit_is_open", lambda: False)
    promoted, unresolved, checked, rejected = collector.verify_review_tickers(["AAA.PA"], 1)
    assert promoted == ["AAA.PA"]
    assert unresolved == []
    assert checked == 1 and rejected == 0

    missing_spread = dict(valid, bid=None, ask=None)
    monkeypatch.setattr(bp, "get_fundamental_info", lambda _symbol: dict(missing_spread))
    promoted, unresolved, _checked, _rejected = collector.verify_review_tickers(["BBB.PA"], 1)
    assert promoted == []
    assert unresolved == ["BBB.PA"]

def test_review_queue_is_loaded_separately_from_history_retries(monkeypatch):
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    state = {
        "version": 3,
        "cree_le": bp.now().isoformat(),
        "curseur": 0,
        "candidats": [],
        "a_reessayer": [],
        "a_verifier": ["AAA.PA", "BBB.AS"],
    }
    monkeypatch.setattr(bp, "github_read", lambda _name: (state, "sha"))
    tickers, cursor, loaded = bp.load_scan_universe()
    assert tickers == ["AAA.PA", "BBB.AS"]
    assert cursor == 0
    assert loaded["a_verifier"] == ["AAA.PA", "BBB.AS"]
    assert loaded["a_reessayer"] == []

def test_daily_value_helper_accepts_yahoo_info_current_price():
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    quote = {"currentPrice": 10.0, "averageDailyVolume3Month": 1000}
    assert bp._quote_daily_value_eur(quote) == 10_000.0

def test_run2_checks_the_triggering_run_artifact_before_download():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "listWorkflowRunArtifacts" in source
    assert 'core.setOutput("artifact_found", "false")' in source
    assert "steps.memory_run.outputs.artifact_found == 'true'" in source
    assert "aucun ancien artefact ne sera substitué" in source

def test_gdelt_negative_results_are_cached():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "ne relance pas Yahoo/GDELT" in source
    assert "_save_news_cache(symbol, fallback)" in source

def test_scan_workflow_runtime_matches_job_timeout():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "--max-runtime 300" in source
    assert 'DUREE_MAX_MINUTES: "300"' in source


# ==========================================================================
# TESTS FONCTIONNELS AJOUTÉS
# ==========================================================================

def test_bootstrap_probability_detects_uptrend_functionally():
    """Un historique synthétique en hausse doit produire p_win > 0.9."""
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
    assert result["p_win"] > 0.9


def test_bootstrap_probability_detects_downtrend_functionally():
    """Un historique synthétique en baisse doit produire p_win faible."""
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
    assert result["p_win"] < 0.5


def test_quote_daily_value_uses_current_price_and_volume():
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    assert bp._quote_daily_value_eur({"currentPrice": 10.0, "averageDailyVolume3Month": 1000}) == 10_000.0
    assert bp._quote_daily_value_eur({"regularMarketPrice": 5.0, "averageVolume": 2000}) == 10_000.0
    assert bp._quote_daily_value_eur({}) == 0.0


def test_quote_spread_pct_computes_from_bid_ask():
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    spread = bp._quote_spread_pct({"bid": 9.95, "ask": 10.05})
    assert spread is not None and abs(spread - 1.0) < 0.1
    assert bp._quote_spread_pct({"bid": None, "ask": None}) is None
    assert bp._quote_spread_pct({}) is None


def test_load_scan_universe_promotes_review_queue_when_primary_empty(monkeypatch):
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    state = {
        "version": 3, "cree_le": bp.now().isoformat(),
        "curseur": 0, "candidats": [], "a_reessayer": [],
        "a_verifier": ["AAA.PA", "BBB.AS", "CCC.DE"],
    }
    monkeypatch.setattr(bp, "github_read", lambda _name: (state, "sha"))
    monkeypatch.setattr(bp, "_active_trash_tickers", lambda: set())
    tickers, cursor, loaded = bp.load_scan_universe()
    assert set(tickers) == {"AAA.PA", "BBB.AS", "CCC.DE"}
    assert cursor == 0


def test_load_scan_universe_filters_trashed(monkeypatch):
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    state = {
        "version": 3, "cree_le": bp.now().isoformat(),
        "curseur": 0, "candidats": ["AAA.PA", "BBB.AS"],
        "a_reessayer": [], "a_verifier": [],
    }
    monkeypatch.setattr(bp, "github_read", lambda _name: (state, "sha"))
    monkeypatch.setattr(bp, "_active_trash_tickers", lambda: {"BBB.AS"})
    tickers, _cursor, _loaded = bp.load_scan_universe()
    assert "BBB.AS" not in tickers


def test_memory_workflow_caches_yfinance_tz_directory():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert ".yfinance_tz_cache/" in source


def test_memory_workflow_drops_wal_and_shm_from_cache():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "cache_bourse.sqlite3-wal" not in source
    assert "cache_bourse.sqlite3-shm" not in source


def test_scanner_workflow_skips_cancelled_memory_runs():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "github.event.workflow_run.conclusion != 'cancelled'" in source


# ==========================================================================
# TESTS AJOUTÉS — Vérifications de robustesse (2026-12-13)
# ==========================================================================

def test_persist_restore_rejects_corrupted_fragment(tmp_path, monkeypatch):
    """Un fragment corrompu doit être rejeté AVANT d'écraser la base locale."""
    import sys
    import gzip
    import sqlite3
    import pytest
    sys.path.insert(0, str(ROOT))
    import persist_history

    local_db = tmp_path / "cache_bourse.sqlite3"
    conn = sqlite3.connect(local_db)
    conn.execute("CREATE TABLE histories(ticker TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO histories VALUES ('TEST')")
    conn.commit()
    conn.close()
    original_bytes = local_db.read_bytes()

    corrupted_gz = tmp_path / "fragment.gz"
    with gzip.open(corrupted_gz, "wb") as f:
        f.write(b"this is not sqlite" * 1000)

    class FakeResult:
        def __init__(self, rc=0, out=b""):
            self.returncode = rc
            self.stdout = out
            self.stderr = b""

    def fake_run(args, **kwargs):
        if "fetch" in args:
            return FakeResult(rc=0)
        if "ls-tree" in args:
            return FakeResult(rc=0, out=b"cache_bourse.sqlite3.gz.part000\n")
        if "show" in args:
            with open(corrupted_gz, "rb") as f:
                return FakeResult(rc=0, out=f.read())
        return FakeResult()

    monkeypatch.setattr(persist_history.subprocess, "run", fake_run)
    monkeypatch.setattr(persist_history, "DB", local_db)
    monkeypatch.setattr(persist_history, "ROOT", tmp_path)

    with pytest.raises(RuntimeError, match="Base SQLite invalide"):
        persist_history.restore()

    assert local_db.exists()
    assert local_db.read_bytes() == original_bytes


def test_safe_symbol_consistency():
    """Les trois implémentations de safe_symbol doivent être identiques."""
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    import collect_market_data as collector
    import suivi

    test_cases = ["ABC^D", "A=B/C", "NORMAL.PA", "EURONEXT^A", "X=Y^Z"]
    for case in test_cases:
        assert bp._safe_symbol(case) == collector.safe_symbol(case) == suivi._safe_symbol(case)


def test_rejection_ttl_is_thirty_days():
    """Le TTL des rejets est passé à 30 jours."""
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "REJECTION_TTL_HOURS = 30 * 24" in source


def test_purge_expired_rejections_exists():
    """La fonction de purge des rejets expirés doit exister et être appelée."""
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _purge_expired_rejections()" in source
    assert "_purge_expired_rejections()" in source