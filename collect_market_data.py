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
        review_rows = [(symbol, "donnees_inconnues", now_ts) for symbol in dict.fromkeys(review or []) if symbol not in set(primary)]
        conn.executemany("INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'review', ?, ?) ON CONFLICT(ticker) DO UPDATE SET tier='review', reason=excluded.reason, updated_at=excluded.updated_at", review_rows)
        trash_rows = [(symbol, "rejet_confirme", now_ts) for symbol in (trash or set())]
        conn.executemany("INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'trash', ?, ?) ON CONFLICT(ticker) DO UPDATE SET tier='trash', reason=excluded.reason, updated_at=excluded.updated_at", trash_rows)
        conn.commit()
    finally:
        conn.close()

def verify_review_tickers(symbols, limit):
    promoted = []
    unresolved = []
    rejected = {}
    isin_updates = {}
    isin_lookup_updates = {}
    registry, lookup_cache = bp._load_isin_memory()
    active_trash = bp._active_trash_tickers()
    checked = 0
    batch = list(dict.fromkeys(str(x).upper() for x in symbols))[:max(0, limit)]
    for index, symbol in enumerate(batch):
        if time.monotonic() >= bp.DEADLINE or bp.yahoo_circuit_is_open():
            unresolved.extend(batch[index:])
            break
        if symbol in active_trash:
            rejected[symbol] = ("deja_en_memoire_poubelle", "")
            checked += 1
            continue
        try:
            info = bp.get_fundamental_info(symbol)
            checked += 1
            if not isinstance(info, dict) or not info:
                unresolved.append(symbol)
                continue
            quote_type = str(info.get("quoteType") or "").upper()
            currency = str(info.get("currency") or "").upper()
            if quote_type and quote_type != "EQUITY":
                rejected[symbol] = ("instrument_non_action", "")
                continue
            if currency and currency != "EUR":
                rejected[symbol] = ("devise_non_eur", "")
                continue
            if not quote_type or not currency:
                unresolved.append(symbol)
                continue
            try:
                price = float(info.get("currentPrice") or info.get("regularMarketPrice") or info.get("regularMarketPreviousClose"))
            except (TypeError, ValueError):
                unresolved.append(symbol)
                continue
            if not math.isfinite(price):
                unresolved.append(symbol)
                continue
            if not (bp.CFG.price_min <= price <= bp.CFG.price_max):
                rejected[symbol] = ("prix_hors_plage", "")
                continue
            daily_value = bp._quote_daily_value_eur(info)
            if daily_value is None:
                unresolved.append(symbol)
                continue
            if daily_value < bp.CFG.prefilter_daily_value:
                rejected[symbol] = ("liquidite_sous_seuil", "")
                continue
            try:
                market_cap = float(info.get("marketCap"))
            except (TypeError, ValueError):
                market_cap = None
            if market_cap is None or not math.isfinite(market_cap):
                unresolved.append(symbol)
                continue
            if market_cap < bp.CFG.min_market_cap:
                rejected[symbol] = ("capitalisation_sous_seuil", "")
                continue
            spread = bp._quote_spread_pct(info)
            if spread is None:
                unresolved.append(symbol)
                continue
            if spread > bp.CFG.max_spread_pct:
                rejected[symbol] = ("spread_trop_eleve", "")
                continue
            isin, source = bp._isin_for_quote(info, symbol, registry, lookup_cache)
            exchange = str(info.get("exchange") or info.get("exchangeCode") or "").upper()
            if not isin:
                if source == "referentiel_confirmed_missing":
                    rejected[symbol] = ("isin_absent_confirme", "")