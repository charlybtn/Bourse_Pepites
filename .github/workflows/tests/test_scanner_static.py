def test_early_liquidity_prefilter_uses_numeric_thresholds():
    import sys
    sys.path.insert(0, str(ROOT))
    import agents_bourse as bp
    assert bp.CFG.prefilter_daily_value == 5000
    assert bp.CFG.min_daily_value == 5000
    assert bp.CFG.min_market_cap == 20_000_000
    assert bp.CFG.max_spread_pct == 2.0
    assert bp.CFG.min_active_volume_ratio == 0.90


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


def test_load_scan_universe_restarts_with_review_queue():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "Univers prioritaire et réserve terminés : nouveau cycle" in source
    assert "file de vérification non vide" in source


def test_verification_counts_only_incomplete_responses():
    source = (ROOT / "collect_market_data.py").read_text(encoding="utf-8")
    assert "incomplete.add(symbol)" in source
    assert "review_incomplete" in source


def test_download_uses_multi_level_index_false_on_split():
    source = (ROOT / "agents_bourse.py").read_text(encoding="utf-8")
    assert "multi_level_index=False" in source


def test_dashboard_theme_aware_price_and_pwin():
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'stroke="var(--txt)" stroke-width="1.6"' in source
    assert "Number(a.p_win)" in source


def test_suivi_records_pwin_and_plow():
    source = (ROOT / "suivi.py").read_text(encoding="utf-8")
    assert '"p_win": alerte.get("p_win")' in source
    assert '"p_low": alerte.get("p_low")' in source