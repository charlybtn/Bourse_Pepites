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


def test_early_liquidity_prefilter_uses_numeric_thresholds():
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    assert bp.CFG.prefilter_daily_value == 5000
    assert bp.CFG.min_daily_value == 5000
    assert bp.CFG.min_market_cap == 20_000_000
    assert bp.CFG.max_spread_pct == 2.0
    assert bp.CFG.min_active_volume_ratio == 0.90
    assert bp.CFG.price_min == 1.0
    assert bp.CFG.price_max == 250.0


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
    assert "export_cumulative_cache(output" in source
    assert "incomplete_symbols=incomplete_symbols" in source
    assert "history_volume_coverage" in source
    assert "bp.save_scan_progress(" in source
    assert "list(dict.fromkeys(failed))" in source
    assert "metadata_path.write_text" in source


def test_screener_applies_configured_universe_filters():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'quote_type_value != "EQUITY"' in source
    assert 'currency_value != "EUR"' in source
    assert "market_cap < CFG.min_market_cap" in source
    assert "spread > CFG.max_spread_pct" in source
    assert 'diagnostics["duplicate_isin"] = duplicates' in source or 'diagnostics["duplicate_isin"] = duplicates_isin' in source
    assert "history_volume_coverage" in source
    assert 'incomplete_reasons.append("type_inconnu")' in source
    assert 'incomplete_reasons.append("capitalisation_inconnue")' in source


def test_currency_is_mandatory_eur():
    """Règle devise : absente ou non-EUR -> trash (jamais incomplete)."""
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'trash_updates[symbol] = ("devise_inconnue", "")' in source
    assert 'trash_updates[symbol] = ("devise_non_eur", "")' in source
    assert '"devise_inconnue": 7 * 86400' in source
    assert '"devise_non_eur": 7 * 86400' in source


def test_yfinance_is_pinned_to_a_known_compatible_minor_line():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "yfinance==0.2.66" in requirements


def test_requirements_contains_pyarrow_and_curl_cffi():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "pyarrow" in requirements
    assert "curl_cffi" in requirements


def test_exchange_query_values_are_valid_for_pinned_yfinance():
    import sys
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    from agents_bourse import EXCHANGES, EquityQuery
    EquityQuery("is-in", ["exchange", *EXCHANGES])
    assert {"FRA", "PAR", "AMS", "MIL", "LSE"} <= set(EXCHANGES)


def test_exchanges_list_restricted_to_primary_markets():
    """Règle 2026-12-18 : secondaires allemandes et MTF retirées."""
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    assert len(bp.EXCHANGES) == 13
    for removed in ("BER", "DUS", "HAM", "MUN", "STU", "TAL", "AQS", "IOB", "LIT", "RIS"):
        assert removed not in bp.EXCHANGES, f"{removed} devrait être retiré"


def test_collector_advances_cursor_without_recounting_previous_batches():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "new_processed_in_batch = len(batch)" in source
    assert "new_processed_total += new_processed_in_batch" in source
    assert "cursor + new_processed_total" in source


def test_memory_workflow_is_manual_and_not_github_scheduled():
    source = (ROOT / ".github/workflows/bourse-pepites-memoire.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert 'schedule:' not in source
    assert "timeout-minutes: 185" in source
    assert "--max-runtime 170" in source
    assert "matrix:" in source
    assert "shard: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]" in source
    assert "SHARD:" in source


def test_scanner_is_manual_and_uses_a_recent_memory_artifact():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "workflow_run:" in source
    assert 'workflows: ["Bourse Pepites Memoire"]' in source
    assert "listWorkflowRuns" in source


def test_collector_has_no_retry_or_review_queue():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "bp.load_rejection_memory()" not in collector
    assert "verify_review_tickers" not in collector
    assert "retry_is_due" not in collector
    assert "retry_register" not in collector
    assert '"review_queue_disabled": True' in collector
    assert '"retry_queue_disabled": True' in collector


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


def test_history_download_uses_config_threads_and_no_max_workers():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'TAILLE_LOT_TELECHARGEMENT", 25' in source
    assert "threads=CFG.yahoo_max_workers" in source
    assert "max_workers=" not in source


def test_atr_logic_is_not_filtered_by_new_universe_rules():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'stop_atr: float = env_float("STOP_ATR_MULTIPLIER", 2.0, 0.1)' in source
    assert 'target = max(CFG.target_min_pct, ind["atr_pct"] * 3)' in source
    assert 'stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)' in source


def test_screener_uses_differentiated_trash_ttl():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS trash_memory" in source
    assert "TRASH_TTL_BY_REASON" in source
    assert '"default": 30 * 86400' in source
    assert "REJECTION_TTL_HOURS = 30 * 24" in source


def test_volatile_trash_reasons_have_shorter_ttl():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    for reason in ("prix_hors_plage", "spread_trop_eleve", "liquidite_sous_seuil", "devise_inconnue", "devise_non_eur"):
        assert f'"{reason}": 7 * 86400' in source, f"TTL 7j manquant pour {reason}"
    assert '"capitalisation_sous_seuil": 14 * 86400' in source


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


def test_yahoo_calls_share_a_minimum_interval():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'YAHOO_INTERVALLE_MIN_SECONDES", "2.0"' in source


def test_isin_is_validated_and_missing_data_is_not_trashed():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'extra_sources._valid_isin(isin)' in source
    assert 'incomplete_reasons.append("type_inconnu")' in source
    assert 'SCREENER_REVIEW_SYMBOLS = sorted(review_symbols)' in source


def test_free_external_sources_are_optional_and_rate_limited():
    source = (ROOT / "market_data_sources.py").read_text(encoding="utf-8")
    assert "fetch_gdelt_news" in source
    assert "GDELT_MIN_INTERVAL = 5.2" in source


def test_history_database_has_permanent_branch_restore_and_save():
    source = (ROOT / "persist_history.py").read_text(encoding="utf-8")
    assert 'BRANCH = f"history-store-{SHARD}" if SHARD else "history-store"' in source
    assert 'def restore()' in source
    assert 'def save()' in source


def test_scanner_run_two_never_updates_followup_from_yahoo():
    suivi = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert "allow_yahoo: bool = False" in suivi


def test_dashboard_uses_theme_aware_price_and_dynamic_target_curve():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'stroke="var(--txt)" stroke-width="1.6"' in source
    assert 'trajectoryColor = reachable ? "var(--ok)" : "var(--ko)"' in source
    assert "Number(a.p_win)" in source
    assert "probability >= 0.5" in source
    assert "requiredDaily" not in source
    assert "targetPoints" in source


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


def test_status_file_is_defined():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'STATUS_FILE = ROOT / "derniere_execution.json"' in source


def test_no_etat_scan_progression_in_run2_git_add():
    source = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "git add suivi.json memoire_alertes.json memoire_rejets_24h.json derniere_execution.json" in source
    assert "etat_scan_progression.json" not in source.split("git add", 1)[1].split("\n", 1)[0]


def test_split_detection_exists():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _detect_split" in source
    assert "history_split_redownload" in source


def test_history_staleness_check_exists():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _history_is_stale" in source
    assert "HISTORY_MAX_AGE_DAYS" in source
    assert '"history_stale"' in source


def test_news_regex_uses_word_boundaries():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _term_in_text" in source
    assert 're.search(rf"(?<!\\w){re.escape(term)}(?!\\w)"' in source


def test_rejection_memory_does_not_skip_scoring():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'if ticker.upper() in rejection_memory:' not in source


def test_detect_split_uses_same_date():
    import sys
    import pandas as pd
    import pytest
    pytest.importorskip("yfinance")
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    idx = pd.date_range("2024-01-01", periods=10, freq="B")
    cached = pd.DataFrame({"Close": [100.0] * 10}, index=idx)
    same_no_split = pd.DataFrame({"Close": [100.0] * 10}, index=idx)
    assert not bp._detect_split(cached, same_no_split)
    same_split = pd.DataFrame({"Close": [50.0] * 10}, index=idx)
    assert bp._detect_split(cached, same_split)


def test_split_replacement_clears_old_history():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def replace_cached_history" in source
    assert "DELETE FROM histories WHERE ticker" in source
    assert "history_split_redownload" in source


def test_sort_index_is_stable():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'sort_index(kind="mergesort")' in source


def test_load_scan_universe_restarts_cleanly():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "Univers prioritaire terminé : nouveau cycle" in source
    assert "file de vérification non vide" not in source


def test_no_retry_or_review_queue_rule_enforced():
    bp_source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert 'state["a_reessayer"] = []' in bp_source
    assert 'state["a_verifier"] = []' in bp_source
    assert "def verify_review_tickers" not in collector
    assert "verify_review_tickers" not in collector


def test_dedupe_by_name_handles_unknown_isin():
    """Règle 2026-12-18 : la dédup par nom normalisé complète la dédup par ISIN."""
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "def _normalize_name(" in source
    assert "duplicates_name" in source
    assert "duplicate_name" in source


def test_download_uses_multi_level_index_false_on_split():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "multi_level_index=False" in source


def test_suivi_records_pwin_and_plow():
    source = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert '"p_win": alerte.get("p_win")' in source
    assert '"p_low": alerte.get("p_low")' in source


def test_spread_unknown_promoted_diagnostic():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "spread_unknown_promoted" in source
    assert "spread is None" in source


def test_screener_bands_filter_cfg_bounds(monkeypatch):
    import sys
    from dataclasses import replace
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    monkeypatch.setattr(bp, "CFG", replace(bp.CFG, price_min=30.0, price_max=100.0))
    bands = bp.screener_bands()
    assert bands == [(30, 60), (60, 120)], bands


def test_screener_bands_default_unchanged(monkeypatch):
    import sys
    from dataclasses import replace
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    monkeypatch.setattr(bp, "CFG", replace(bp.CFG, price_min=1.0, price_max=250.0))
    bands = bp.screener_bands()
    assert len(bands) == 6
    assert bands[0][0] == 1.0 and bands[-1][1] == 250.0


def test_github_write_writes_local_copy_on_success(monkeypatch, tmp_path):
    import json as _json
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp

    monkeypatch.setattr(bp, "ROOT", tmp_path)
    monkeypatch.setattr(bp, "DRY_RUN", False)
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"content": {"sha": "abc"}}

    monkeypatch.setattr(bp.requests, "put", lambda *a, **k: FakeResponse())
    monkeypatch.setattr(bp, "github_read", lambda name: ({"old": True}, "abc"))

    ok = bp.github_write("test.json", {"new": True}, "test")
    assert ok is True
    written = tmp_path / "test.json"
    assert written.exists()
    assert _json.loads(written.read_text(encoding="utf-8")) == {"new": True}