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
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN", 10_000' in source
    assert "_quote_daily_value_eur" in source
    assert "unknown_liquidity += 1" in source
    assert "elif daily_value < CFG.prefilter_daily_value" in source
    # Le seuil final de liquidité existant reste indépendant.
    assert 'VALEUR_JOUR_MIN", 10_000' in source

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
    assert "bp.save_scan_progress(state, next_cursor" in source
    assert "metadata_path.write_text" in source

def test_screener_applies_only_defensible_universe_filters():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'quote.get("quoteType") == "EQUITY"' in source
    assert 'currency == "EUR"' in source
    assert 'PRE_FILTRE_VALEUR_JOUR_MIN", 10_000' in source
    assert 'PRIX_MIN", 1.0' in source and 'PRIX_MAX", 250.0' in source

def test_yfinance_is_pinned_to_a_known_compatible_minor_line():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "yfinance==0.2.66" in requirements



def test_collector_uses_fundamental_cache_and_persistent_news_cache():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "bp.get_fundamental_info(symbol)" in source
    assert "bp._download_fundamental_info(symbol)" not in source
    scanner = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'CREATE TABLE IF NOT EXISTS news' in scanner
    assert 'CREATE TABLE IF NOT EXISTS fundamentals' in scanner


def test_collector_retry_queue_does_not_starve_new_candidates():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "def select_collection_universe(" in source
    assert "selected_retries = retries[:max(0, retry_limit)]" in source
    assert "pending_new = candidates[cursor:]" in source


def test_yahoo_rate_limit_opens_circuit_breaker():
    scanner = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "YAHOO_CIRCUIT_OPEN = True" in scanner
    assert "Coupe-circuit Yahoo activé" in collector


def test_second_workflow_records_deterministic_rejections_for_24h():
    scanner = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert 'REJECTION_MEMORY_TTL = timedelta(hours=24)' in scanner
    assert 'save_rejection_memory(rejected_by_funnel)' in scanner
    assert 'expires_at' in scanner


def test_first_workflow_skips_recently_rejected_tickers_before_history_download():
    collector = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert 'rejected_memory = bp.load_rejection_memory()' in collector
    assert 'tickers = [symbol for symbol in tickers if symbol not in rejected_symbols]' in collector
    assert 'rejection_memory_skipped_24h' in collector

