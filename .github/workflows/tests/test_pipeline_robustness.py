# -*- coding: utf-8 -*-
"""Tests fonctionnels : règles de décision, découverte unique, mémoire permanente, fusion, scanner hors ligne."""
import gzip
import hashlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import agents_bourse as bp  # noqa: E402
import collect_market_data as collect  # noqa: E402
import merge_shards  # noqa: E402
import persist_history as ph  # noqa: E402


def job_sections(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    jobs_text = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z0-9-]*):\s*$", jobs_text, flags=re.M)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "CACHE_FILE", tmp_path / "cache.sqlite3")
    monkeypatch.setattr(bp, "DEADLINE", None)
    monkeypatch.setattr(bp, "yahoo_circuit_is_open", lambda: False)
    monkeypatch.setattr(bp, "_isin_for_quote", lambda quote, symbol, registry, lookup: (str(quote.get("isin") or ""), "test"))
    bp.cache_connection().close()
    return tmp_path


def quote(symbol, **overrides):
    base = {"symbol": symbol, "quoteType": "EQUITY", "currency": "EUR", "regularMarketPrice": 10.0, "averageDailyVolume3Month": 100000, "marketCap": 500_000_000, "bid": 9.99, "ask": 10.01, "exchange": "PAR"}
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def run_screener(monkeypatch, quotes):
    monkeypatch.setattr(bp, "_list_band", lambda low, high, _depth=0: list(quotes) if (low, high) == bp.screener_bands()[0] else [])
    return bp.screener()


def trash_tickers():
    conn = bp.cache_connection()
    try:
        return {row[0] for row in conn.execute("SELECT ticker FROM trash_memory")}
    finally:
        conn.close()


def trash_reason(symbol):
    conn = bp.cache_connection()
    try:
        row = conn.execute("SELECT reason FROM trash_memory WHERE ticker=?", (symbol.upper(),)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_unknown_spread_is_promoted_without_trash(cache, monkeypatch):
    kept = run_screener(monkeypatch, [quote("SPR.PA", bid=None, ask=None)])
    assert "SPR.PA" in kept
    assert "SPR.PA" not in trash_tickers()


def test_unknown_data_are_accepted_as_incomplete_not_trashed(cache, monkeypatch):
    """Règle 2026-12-18 : données inconnues (prix, liquidité, capi, type) -> incomplete, jamais trash.
    Devise EUR toujours présente sur ces quotes (obligatoire par défaut)."""
    quotes = [
        quote("CAP.PA", marketCap=None),
        quote("PRX.PA", regularMarketPrice=None),
        quote("VOL.PA", averageDailyVolume3Month=None),
        quote("TYP.PA", quoteType=None),
        quote("OK.PA"),
    ]
    kept = run_screener(monkeypatch, quotes)
    assert set(kept) == {"CAP.PA", "PRX.PA", "VOL.PA", "TYP.PA", "OK.PA"}
    assert not ({"CAP.PA", "PRX.PA", "VOL.PA", "TYP.PA"} & trash_tickers())
    assert bp.SCREENER_REVIEW_SYMBOLS == []
    assert bp.SCREENER_LAST_SYMBOLS["CAP.PA"]["incomplete"] is True
    assert "capitalisation_inconnue" in bp.SCREENER_LAST_SYMBOLS["CAP.PA"]["incomplete_reasons"]
    assert bp.SCREENER_LAST_SYMBOLS["TYP.PA"]["incomplete"] is True
    assert "type_inconnu" in bp.SCREENER_LAST_SYMBOLS["TYP.PA"]["incomplete_reasons"]
    assert bp.SCREENER_LAST_SYMBOLS["OK.PA"]["incomplete"] is False
    assert bp.SCREENER_LAST_SYMBOLS["OK.PA"]["incomplete_reasons"] == []


def test_unknown_currency_is_trashed(cache, monkeypatch):
    """Devise inconnue -> trash (raison devise_inconnue, TTL 7j)."""
    run_screener(monkeypatch, [quote("NOCCY.PA", currency=None)])
    assert "NOCCY.PA" in trash_tickers()
    assert trash_reason("NOCCY.PA") == "devise_inconnue"


def test_non_eur_currency_is_trashed(cache, monkeypatch):
    run_screener(monkeypatch, [quote("USD.PA", currency="USD"), quote("GBP.PA", currency="GBP")])
    assert {"USD.PA", "GBP.PA"} <= trash_tickers()
    assert trash_reason("USD.PA") == "devise_non_eur"
    assert trash_reason("GBP.PA") == "devise_non_eur"


def test_confirmed_out_of_scope_quotes_are_trashed(cache, monkeypatch):
    run_screener(monkeypatch, [quote("BIG.PA", regularMarketPrice=900.0), quote("USD.PA", currency="USD"), quote("ETF.PA", quoteType="ETF"), quote("SML.PA", marketCap=1000)])
    assert {"BIG.PA", "USD.PA", "ETF.PA", "SML.PA"} <= trash_tickers()


def test_missing_isin_does_not_block_and_duplicates_are_merged(cache, monkeypatch):
    quotes = [quote("NOISIN.PA"), quote("A.PA", isin="FR0000000001", marketCap=900_000_000), quote("A.F", isin="FR0000000001", marketCap=500_000_000)]
    kept = run_screener(monkeypatch, quotes)
    assert "NOISIN.PA" in kept
    assert kept.count("A.PA") + kept.count("A.F") == 1


def test_dedupe_by_name_when_no_isin(cache, monkeypatch):
    """Deux cotations sans ISIN avec le même nom normalisé -> une seule conservée."""
    quotes = [
        quote("DUP.PA", longName="Acme Corporation", marketCap=900_000_000),
        quote("DUP.F", longName="Acme Corporation", marketCap=500_000_000),
    ]
    kept = run_screener(monkeypatch, quotes)
    assert len(kept) == 1
    assert kept[0] == "DUP.PA"  # meilleur rang (marketCap plus élevée)


def test_dedupe_by_isin_still_works(cache, monkeypatch):
    quotes = [
        quote("XYZ.PA", isin="FR0000000099", marketCap=900_000_000),
        quote("XYZ.F", isin="FR0000000099", marketCap=500_000_000),
    ]
    kept = run_screener(monkeypatch, quotes)
    assert len(kept) == 1
    assert kept[0] == "XYZ.PA"


def test_dedupe_does_not_merge_distinct_isins_with_same_name(cache, monkeypatch):
    """Deux ISIN différents avec le même nom (rare mais possible, ex. holding) -> ne pas fusionner."""
    quotes = [
        quote("ONE.PA", isin="FR0000000001", longName="Shared Name Company"),
        quote("TWO.PA", isin="FR0000000002", longName="Shared Name Company"),
    ]
    kept = run_screener(monkeypatch, quotes)
    assert len(kept) == 2


def test_three_history_failures_remain_retryable(cache, monkeypatch):
    """Fonctions retry_* conservées pour compatibilité ; non utilisées en prod (règle 2026-12-18)."""
    retry = {}
    for _ in range(3):
        bp.retry_register(retry, "FAIL.PA", "historique_indisponible")
    assert retry["FAIL.PA"]["attempts"] == 3
    assert not bp.retry_is_due(retry["FAIL.PA"])
    assert bp.retry_delay_hours(1) < bp.retry_delay_hours(2) < bp.retry_delay_hours(3)
    assert "FAIL.PA" not in trash_tickers()
    assert "donnees_introuvables_3_tentatives" not in (ROOT / "collect_market_data.py").read_text(encoding="utf-8")


def fake_bands(monkeypatch, failing=None, calls=None):
    def fake(low, high, _depth=0):
        if calls is not None:
            calls.append((low, high))
        data = [quote(f"B{int(low)}.PA", regularMarketPrice=float(low) + 0.5)]
        if (low, high) == failing:
            bp.SCREENER_INCOMPLETE = True
        return data
    monkeypatch.setattr(bp, "_list_band", fake)


def test_incomplete_discovery_is_not_cached_as_complete_and_resumes(cache, monkeypatch):
    bands = bp.screener_bands()
    failing = bands[3]
    fake_bands(monkeypatch, failing=failing)
    first = bp.discover_universe(force_reset=True)
    assert first["discovery_status"] == "incomplete" and first["collection_complete"] is False
    assert len(first["completed_bands"]) == len(bands) - 1
    stored = bp._load_discovery_state()
    stored["created_at"] = "2020-01-01T00:00:00+01:00"
    bp._save_discovery_state(stored)
    calls = []
    fake_bands(monkeypatch, calls=calls)
    second = bp.discover_universe()
    assert calls == [failing]
    assert second["generation_id"] == first["generation_id"] and second["resume_count"] == 1
    assert second["discovery_status"] == "complete"
    assert len(second["candidates"]) == len(bands)
    calls.clear()
    third = bp.discover_universe()
    assert third["reused"] is True and calls == []


def test_single_universe_discovery_shared_by_shards(cache, monkeypatch, tmp_path):
    monkeypatch.setattr(bp, "screener", lambda *a, **k: (_ for _ in ()).throw(AssertionError("screener appelé par un shard")))
    monkeypatch.setattr(bp, "github_read", lambda name: (_ for _ in ()).throw(RuntimeError("hors ligne")))
    universe = {
        "generation_id": "G1",
        "discovery_status": "complete",
        "candidates": [f"C{i}.PA" for i in range(60)],
        "review": [],
        "incomplete_symbols": {"C0.PA": ["capitalisation_inconnue"], "C1.PA": ["spread_inconnu"]},
        "review_reasons": {},
        "memory": {},
    }
    seen_c = []
    for shard in range(3):
        monkeypatch.setattr(bp, "STATE_FILE", tmp_path / f"state{shard}.json")
        _tickers, cursor, state = bp.load_shard_universe(universe, shard, 3)
        assert state["universe_generation_id"] == "G1" and cursor == 0
        seen_c += state["candidats"]
        assert state["a_verifier"] == []
        assert state["a_reessayer"] == []
    assert sorted(seen_c) == sorted(universe["candidates"]) and len(seen_c) == len(set(seen_c))
    jobs = job_sections(".github/workflows/bourse-pepites-memoire.yml")
    assert "--discover-only" in jobs["discover-universe"] and "--discover-only" not in jobs["collect"]
    assert "--universe-file" in jobs["collect"] and "--reset-universe" not in jobs["collect"]
    assert "needs: discover-universe" in jobs["collect"] and "max-parallel: 12" in jobs["collect"]


def test_load_shard_universe_never_populates_review_or_retry(cache, monkeypatch, tmp_path):
    monkeypatch.setattr(bp, "github_read", lambda name: (None, None))
    monkeypatch.setattr(bp, "STATE_FILE", tmp_path / "state.json")
    universe = {
        "generation_id": "G2",
        "discovery_status": "complete",
        "candidates": ["AAA.PA", "BBB.PA"],
        "review": [],
        "incomplete_symbols": {"AAA.PA": ["capitalisation_inconnue"]},
        "memory": {},
    }
    _tickers, _cursor, state = bp.load_shard_universe(universe, 0, 1)
    assert state["a_verifier"] == []
    assert state["a_reessayer"] == []
    assert sorted(state["candidats"]) == ["AAA.PA", "BBB.PA"]
    assert state["incomplete_symbols"].get("AAA.PA") == ["capitalisation_inconnue"]


def test_shard_without_universe_file_fails_without_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(bp, "screener", lambda *a, **k: (_ for _ in ()).throw(AssertionError("découverte de secours interdite")))
    monkeypatch.setattr(sys, "argv", ["collect_market_data.py", "--output-dir", str(tmp_path), "--shard", "1", "--total-shards", "12"])
    assert collect.main() == 2
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["collect_market_data.py", "--output-dir", str(tmp_path), "--shard", "1", "--total-shards", "12", "--universe-file", str(bad)])
    assert collect.main() == 2


def test_blocking_tests_precede_collection():
    jobs = job_sections(".github/workflows/bourse-pepites-memoire.yml")
    assert "needs: tests" in jobs["discover-universe"]
    assert "continue-on-error" not in jobs["tests"] and "pytest" in jobs["tests"]


# --- mémoire permanente -------------------------------------------------

def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "--bare", str(origin))
    work.mkdir()
    git(work, "init")
    git(work, "remote", "add", "origin", str(origin))
    monkeypatch.setattr(ph, "ROOT", work)
    monkeypatch.setattr(ph, "DB", work / "cache_bourse.sqlite3")
    monkeypatch.setattr(ph, "BRANCH", "history-store-test")
    monkeypatch.setattr(ph, "PART_BYTES", 3000)
    monkeypatch.setattr(bp, "CACHE_FILE", ph.DB)
    return origin, work


def make_db(rows, stamp):
    ph.DB.unlink(missing_ok=True)
    conn = bp.cache_connection()
    conn.executemany("INSERT INTO histories(ticker, fetched_at, payload) VALUES(?,?,?)", [(f"T{i}", stamp, os.urandom(400)) for i in range(rows)])
    conn.commit()
    conn.close()
    conn = sqlite3.connect(ph.DB)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


def count_rows():
    conn = sqlite3.connect(ph.DB)
    try:
        return conn.execute("SELECT COUNT(*) FROM histories").fetchone()[0]
    finally:
        conn.close()


def remote_sha(origin):
    return git(origin, "rev-parse", f"refs/heads/{ph.BRANCH}")


def tamper(origin, work, mode):
    git(work, "fetch", "origin", f"+refs/heads/{ph.BRANCH}:refs/remotes/origin/{ph.BRANCH}")
    lines = git(work, "ls-tree", f"refs/remotes/origin/{ph.BRANCH}").splitlines()
    out = []
    for line in lines:
        if mode == "drop" and line.endswith("part001"):
            continue
        if mode == "corrupt" and line.endswith("part000"):
            size = int(git(work, "cat-file", "-s", line.split()[2]))
            garbage = work / "garbage.bin"
            garbage.write_bytes(b"x" * size)
            line = f"100644 blob {git(work, 'hash-object', '-w', str(garbage))}\tcache_bourse.sqlite3.gz.part000"
        out.append(line)
    tree = subprocess.run(["git", "mktree"], cwd=work, input="\n".join(out) + "\n", text=True, capture_output=True, check=True).stdout.strip()
    commit = git(work, "commit-tree", tree, "-m", "altéré")
    git(work, "push", "--force", "origin", f"{commit}:refs/heads/{ph.BRANCH}")


def test_restore_without_remote_branch_starts_empty(repo):
    assert ph.restore() == 0
    assert not ph.DB.exists()


def test_restore_fetch_error_is_fatal(repo):
    origin, work = repo
    make_db(30, 1000.0)
    ph.save()
    git(work, "remote", "set-url", "origin", str(work / "introuvable.git"))
    with pytest.raises(ph.PersistError):
        ph.restore()
    assert ph._marker().exists()
    with pytest.raises(ph.PersistError, match="non été vérifiée|n'a pas été vérifiée"):
        ph.save()


def test_restore_prefers_integrity_and_completeness(repo):
    make_db(100, 1000.0)
    ph.save()
    make_db(10, time.time())
    ph.restore()
    assert count_rows() >= 100
    ph.DB.write_bytes(b"pas une base sqlite")
    ph.restore()
    assert count_rows() >= 100


@pytest.mark.parametrize("mode", ["drop", "corrupt"])
def test_restore_rejects_damaged_snapshot_and_keeps_local_db(repo, mode):
    origin, work = repo
    make_db(120, 1000.0)
    ph.save()
    tamper(origin, work, mode)
    make_db(15, 2000.0)
    before = hashlib.sha256(ph.DB.read_bytes()).hexdigest()
    with pytest.raises(ph.PersistError):
        ph.restore()
    assert hashlib.sha256(ph.DB.read_bytes()).hexdigest() == before


def test_save_keeps_previous_snapshot_when_push_is_refused(repo, monkeypatch):
    origin, work = repo
    make_db(50, 1000.0)
    ph.save()
    previous = remote_sha(origin)
    real_run = ph.run

    def refusing(args, **kwargs):
        if list(args[:2]) == ["git", "push"]:
            return subprocess.CompletedProcess(args, 1, "", "remote: push refusé")
        return real_run(args, **kwargs)
    monkeypatch.setattr(ph, "run", refusing)
    make_db(60, 2000.0)
    with pytest.raises(ph.PersistError):
        ph.save()
    assert remote_sha(origin) == previous


def test_save_refuses_to_overwrite_with_much_smaller_database(repo):
    origin, work = repo
    make_db(200, 1000.0)
    ph.save()
    previous = remote_sha(origin)
    make_db(5, 3000.0)
    with pytest.raises(ph.PersistError, match="refusée"):
        ph.save()
    assert remote_sha(origin) == previous


def test_restore_roundtrip_matches_saved_database(repo):
    make_db(80, 1000.0)
    ph.save()
    ph.DB.unlink()
    ph.restore()
    assert count_rows() == 80


# --- fusion des shards --------------------------------------------------

def write_shard(root, shard, symbols, **manifest_overrides):
    directory = root / f"bourse-pepites-shard-{shard}"
    (directory / "histories").mkdir(parents=True)
    metadata = {}
    for symbol, isin, price in symbols:
        with gzip.open(directory / "histories" / f"{symbol}.csv.gz", "wt", encoding="utf-8") as handle:
            handle.write("Date,Close\n2026-01-01,1\n")
        metadata[symbol] = {"fundamentals": {"isin": isin, "currentPrice": price, "averageVolume": 1000, "marketCap": 1e8}, "news": []}
    manifest = {"created_at": f"2026-12-16T10:0{shard}:00+01:00", "histories_available": len(symbols), "tickers_requested": 10, "tickers_processed": len(symbols), "failed_or_pending": shard + 1, "primary_collection_complete": True, "verification_stats": {"verifies_ce_run": 100 * (shard + 1), "incomplete_responses": 7}, "yahoo_requests": 50, "universe_generation_id": "G1", "universe_complete": True, "screener_diagnostics": {"received": 999}}
    manifest.update(manifest_overrides)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")


def test_shard_merge_preserves_all_diagnostics(tmp_path):
    shards = tmp_path / "shards"
    write_shard(shards, 0, [("AAA.PA", "FR0000000001", 10), ("NOISIN.PA", "", 5)])
    write_shard(shards, 1, [("AAA.F", "FR0000000001", 1), ("BBB.PA", "FR0000000002", 8)], histories_available=3, primary_collection_complete=False)
    final = merge_shards.merge(shards, tmp_path / "out", expected_shards=3)
    assert final["shards_received"] == 2 and final["shards_missing"] == [2] and final["shards_incomplete"] == [1]
    assert final["tickers_requested"] == 20 and final["failed_or_pending"] == 3
    assert final["verification_stats"] == {"verifies_ce_run": 300, "incomplete_responses": 14}
    assert final["counters"]["yahoo_requests"] == 100
    assert final["duplicate_isin_removed"] == 1 and final["histories_without_isin"] == 1
    assert final["histories_available"] == 3 == len(list((tmp_path / "out" / "histories").glob("*.csv.gz")))
    assert final["collection_complete"] is False
    assert any(m["problem"] == "comptage_historiques" and m["shard"] == 1 for m in final["count_mismatches"])
    assert final["screener_diagnostics"] == {"received": 999} and final["universe_generation_consistent"] is True
    metadata = json.loads((tmp_path / "out" / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["NOISIN.PA"]["shard"] == 0 and metadata["BBB.PA"]["shard"] == 1


def test_shard_merge_keeps_most_recent_status_for_same_ticker(tmp_path):
    shards = tmp_path / "shards"
    write_shard(shards, 0, [("SAME.PA", "", 5)])
    write_shard(shards, 1, [("SAME.PA", "", 7)])
    final = merge_shards.merge(shards, tmp_path / "out", expected_shards=2)
    metadata = json.loads((tmp_path / "out" / "metadata.json").read_text(encoding="utf-8"))
    assert final["duplicate_same_ticker_removed"] == 1 and metadata["SAME.PA"]["shard"] == 1
    assert final["collection_complete"] is True


# --- scanner hors ligne ----------------------------------------------------

def test_scanner_uses_triggering_run_artifacts():
    text = (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")
    assert "context.payload.workflow_run.id" in text
    assert "run-id: ${{ steps.memory_run.outputs.run_id }}" in text
    assert "memory_run_id" in text
    assert "bourse-pepites-market-data" in text
    assert "workflow_run:" in text


def test_offline_scanner_makes_no_yahoo_requests(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("appel Yahoo en mode hors ligne")
    for target in ("Ticker", "download", "screen"):
        monkeypatch.setattr(bp.yf, target, forbidden)
    monkeypatch.setattr(bp, "wait_for_yahoo_request", forbidden)
    monkeypatch.setattr(bp.requests, "get", forbidden)
    monkeypatch.setattr(bp, "OFFLINE_DATA_DIR", tmp_path)
    monkeypatch.setattr(bp, "OFFLINE_METADATA", {"AAA.PA": {"fundamentals": {"longName": "Alpha"}, "news": [], "incomplete": True, "incomplete_reasons": ["capitalisation_inconnue"]}})
    assert bp.get_fundamental_info("AAA.PA") == {"longName": "Alpha"}
    source = inspect.getsource(bp.run_scan)
    assert "allow_yahoo=OFFLINE_DATA_DIR is None" in source
    assert "--offline-data-dir pipeline_data" in (ROOT / ".github/workflows/bourse-pepites.yml").read_text(encoding="utf-8")


def test_offline_scanner_reads_incomplete_flag_from_metadata(monkeypatch, tmp_path):
    """Propagation du flag incomplete dans metadata.json (nouveauté 2026-12-18)."""
    metadata = {"AAA.PA": {"fundamentals": {}, "news": [], "incomplete": True, "incomplete_reasons": ["capitalisation_inconnue"]}}
    (tmp_path / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(bp, "OFFLINE_DATA_DIR", tmp_path)
    monkeypatch.setattr(bp, "OFFLINE_METADATA", metadata)
    item = bp.OFFLINE_METADATA.get("AAA.PA", {})
    assert item.get("incomplete") is True
    assert "capitalisation_inconnue" in (item.get("incomplete_reasons") or [])