#!/usr/bin/env python3
from __future__ import annotations
import argparse, hashlib, json, logging, math, os, re, sqlite3, time
from pathlib import Path
import pandas as pd
import yfinance as yf
import agents_bourse as bp
import market_data_sources as extra_sources

LOG = logging.getLogger("collect_market_data")
YAHOO_CIRCUIT_OPEN = False
NEWS_FETCH_FAILED = set()

def safe_symbol(symbol):
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", symbol)

def _shard_filter(tickers, shard, total_shards):
    if total_shards <= 1:
        return tickers
    filtered = []
    for t in tickers:
        h = int(hashlib.md5(t.encode()).hexdigest(), 16)
        if h % total_shards == shard:
            filtered.append(t)
    return filtered

def _cached_news(symbol):
    conn = bp.cache_connection()
    try:
        row = conn.execute("SELECT fetched_at, payload FROM news WHERE ticker = ?", (symbol,)).fetchone()
        if not row or time.time() - float(row[0]) > bp.CACHE_TTL_HOURS * 3600:
            return None
        value = json.loads(row[1])
        return value if isinstance(value, list) else None
    except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
        return None
    finally:
        conn.close()

def _save_news_cache(symbol, articles):
    conn = bp.cache_connection()
    try:
        conn.execute("INSERT INTO news(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (symbol, time.time(), json.dumps(articles, ensure_ascii=False, default=str)))
        conn.commit()
    except sqlite3.Error as exc:
        LOG.debug("Cache actualités indisponible %s (%s)", symbol, type(exc).__name__)
    finally:
        conn.close()

def fetch_news(symbol, company_name=""):
    global YAHOO_CIRCUIT_OPEN
    cached = _cached_news(symbol)
    if cached is not None:
        bp.count("news_cache_hits")
        return cached
    if YAHOO_CIRCUIT_OPEN or bp.YAHOO_CIRCUIT_OPEN:
        fallback = extra_sources.fetch_gdelt_news(symbol, company_name)
        if fallback:
            bp.count("gdelt_news_fallbacks")
        _save_news_cache(symbol, fallback)
        return fallback
    try:
        bp.wait_for_yahoo_request(f"actualités {symbol}")
        raw = yf.Ticker(symbol).news or []
    except Exception as exc:
        LOG.warning("Actualités Yahoo indisponibles pour %s (%s); tentative GDELT", symbol, type(exc).__name__)
        if bp.is_yahoo_rate_limit_error(exc):
            YAHOO_CIRCUIT_OPEN = True
            bp.open_yahoo_circuit(f"actualités {symbol}: {type(exc).__name__}: {exc}")
        fallback = extra_sources.fetch_gdelt_news(symbol, company_name)
        if fallback:
            bp.count("gdelt_news_fallbacks")
        _save_news_cache(symbol, fallback)
        return fallback
    result = []
    for item in raw:
        content = item.get("content", item) if isinstance(item, dict) else {}
        title = content.get("title") or item.get("title")
        if not title:
            continue
        published = content.get("pubDate") or item.get("providerPublishTime")
        if isinstance(published, str):
            try:
                published = pd.Timestamp(published).timestamp()
            except Exception:
                published = time.time()
        canonical = content.get("canonicalUrl") or {}
        provider = content.get("provider") or {}
        if not isinstance(provider, dict):
            provider = {}
        result.append({"title": str(title), "summary": str(content.get("summary") or item.get("summary") or ""), "providerPublishTime": float(published or time.time()), "publisher": str(provider.get("displayName") or item.get("publisher") or ""), "url": str(canonical.get("url") or item.get("link") or "")})
    if not result:
        result = extra_sources.fetch_gdelt_news(symbol, company_name)
        if result:
            bp.count("gdelt_news_fallbacks")
    _save_news_cache(symbol, result)
    return result

def _set_universe_membership(primary, secondary, reasons, review=None, trash=None):
    conn = bp.cache_connection()
    now_ts = time.time()
    try:
        conn.execute("UPDATE universe_membership SET tier='archived', updated_at=? WHERE tier IN ('primary','secondary','review')", (now_ts,))
        conn.executemany("INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'primary', '', ?) ON CONFLICT(ticker) DO UPDATE SET tier='primary', reason='', updated_at=excluded.updated_at", [(symbol, now_ts) for symbol in dict.fromkeys(primary)])
        secondary_rows = [(symbol, ",".join(reasons.get(symbol, [])), now_ts) for symbol in dict.fromkeys(secondary) if symbol not in set(primary)]
        conn.executemany("INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'secondary', ?, ?) ON CONFLICT(ticker) DO UPDATE SET tier='secondary', reason=excluded.reason, updated_at=excluded.updated_at", secondary_rows)
        trash_rows = [(symbol, "rejet_confirme", now_ts) for symbol in (trash or set())]
        conn.executemany("INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'trash', ?, ?) ON CONFLICT(ticker) DO UPDATE SET tier='trash', reason=excluded.reason, updated_at=excluded.updated_at", trash_rows)
        conn.commit()
    finally:
        conn.close()

def export_cumulative_cache(output):
    primary_dir = output / "histories"
    secondary_dir = output / "histories_secondary"
    for directory in (primary_dir, secondary_dir):
        directory.mkdir(parents=True, exist_ok=True)
        for old_file in directory.glob("*.csv.gz"):
            old_file.unlink(missing_ok=True)
    conn = bp.cache_connection()
    primary_count = secondary_count = duplicate_history_excluded = 0
    metadata = {}
    try:
        cutoff = time.time() - bp.CACHE_TTL_HOURS * 3600
        membership = {str(symbol): (str(tier), str(reason or "")) for symbol, tier, reason in conn.execute("SELECT ticker, tier, reason FROM universe_membership").fetchall()}
        fund_rows = conn.execute("SELECT ticker, payload FROM fundamentals WHERE fetched_at >= ?", (cutoff,)).fetchall()
        fundamentals_by_symbol = {}
        for symbol, payload in fund_rows:
            try:
                info = json.loads(payload)
                if isinstance(info, dict):
                    fundamentals_by_symbol[symbol] = info
                    metadata.setdefault(symbol, {})["fundamentals"] = info
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        for symbol, isin in conn.execute("SELECT ticker, isin FROM isin_registry").fetchall():
            fundamentals_by_symbol.setdefault(symbol, {})["isin"] = isin
        best_by_isin = {}
        duplicate_symbols = set()
        for symbol, info in fundamentals_by_symbol.items():
            isin = str(info.get("isin") or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
                continue
            try:
                price = float(info.get("currentPrice") or info.get("regularMarketPrice") or 0)
                volume = float(info.get("averageDailyVolume3Month") or info.get("averageVolume") or 0)
                market_cap = float(info.get("marketCap") or 0)
            except (TypeError, ValueError):
                price, volume, market_cap = 0.0, 0.0, 0.0
            tier = membership.get(symbol, ("secondary", ""))[0]
            rank = (1 if tier == "primary" else 0, 1 if info.get("isPrimaryListing") is True else 0, price * volume, market_cap)
            previous = best_by_isin.get(isin)
            if previous is None:
                best_by_isin[isin] = (symbol, rank)
            else:
                duplicate_symbols.add(symbol if rank <= previous[1] else previous[0])
                if rank > previous[1]:
                    best_by_isin[isin] = (symbol, rank)
        rows = conn.execute("SELECT ticker, payload FROM histories ORDER BY ticker")
        for symbol, payload in rows:
            tier, _reason = membership.get(symbol, ("unclassified", ""))
            if tier not in {"primary", "secondary"}:
                continue
            if symbol in duplicate_symbols:
                duplicate_history_excluded += 1
                continue
            try:
                import pickle
                frame = bp.clean_history(pickle.loads(payload))
            except Exception:
                continue
            if len(frame) < 210:
                continue
            if tier == "primary":
                if bp.history_volume_coverage(frame, 60) < bp.CFG.min_active_volume_ratio:
                    continue
                frame.to_csv(primary_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                primary_count += 1
            else:
                frame.to_csv(secondary_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                secondary_count += 1
        news_rows = conn.execute("SELECT ticker, payload FROM news WHERE fetched_at >= ?", (cutoff,)).fetchall()
        for symbol, payload in news_rows:
            try:
                metadata.setdefault(symbol, {})["news"] = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
    finally:
        conn.close()
    (output / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
    return primary_count, secondary_count, len(metadata), duplicate_history_excluded

def run_discovery(args, output):
    state = bp.discover_universe(force_reset=args.reset_universe)
    payload = bp.build_universe_payload(state)
    (output / "universe.json").write_text(json.dumps(payload, ensure