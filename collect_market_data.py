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
    incomplete = set()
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
                incomplete.add(symbol)
                continue
            try:
                price = float(info.get("currentPrice") or info.get("regularMarketPrice") or info.get("regularMarketPreviousClose"))
            except (TypeError, ValueError):
                unresolved.append(symbol)
                incomplete.add(symbol)
                continue
            if not math.isfinite(price):
                unresolved.append(symbol)
                incomplete.add(symbol)
                continue
            if not (bp.CFG.price_min <= price <= bp.CFG.price_max):
                rejected[symbol] = ("prix_hors_plage", "")
                continue
            daily_value = bp._quote_daily_value_eur(info)
            if daily_value is None:
                unresolved.append(symbol)
                incomplete.add(symbol)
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
                incomplete.add(symbol)
                continue
            if market_cap < bp.CFG.min_market_cap:
                rejected[symbol] = ("capitalisation_sous_seuil", "")
                continue
            spread = bp._quote_spread_pct(info)
            if spread is None:
                # Option B : le spread inconnu ne bloque plus. On continue.
                bp.count("spread_unknown_in_review")
            elif spread > bp.CFG.max_spread_pct:
                rejected[symbol] = ("spread_trop_eleve", "")
                continue
            isin, source = bp._isin_for_quote(info, symbol, registry, lookup_cache)
            exchange = str(info.get("exchange") or info.get("exchangeCode") or "").strip().upper()
            if not isin:
                if source == "referentiel_confirmed_missing":
                    isin_lookup_updates[(symbol, exchange)] = ("", "confirmed_missing", 30 * 86400)
                else:
                    status = source.replace("referentiel_", "")
                    isin_lookup_updates[(symbol, exchange)] = ("", status, 6 * 3600)
            else:
                isin_updates[symbol] = (isin, source)
            promoted.append(symbol)
        except Exception as exc:
            unresolved.append(symbol)
            if bp.is_yahoo_rate_limit_error(exc):
                bp.open_yahoo_circuit(f"vérification {symbol}: {type(exc).__name__}")
                unresolved.extend(batch[batch.index(symbol) + 1:])
                break
            LOG.warning("Vérification différée pour %s (%s)", symbol, type(exc).__name__)
    bp._record_trash_many(rejected)
    bp._save_isin_many(isin_updates)
    bp._save_isin_lookup_many(isin_lookup_updates)
    return list(dict.fromkeys(promoted)), list(dict.fromkeys(unresolved)), checked, len(rejected), incomplete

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
    (output / "universe.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    summary = {k: payload.get(k) for k in ("generation_id", "created_at", "updated_at", "discovery_status", "collection_complete", "reused", "resume_count", "total_bands", "completed_bands", "incomplete_bands", "last_band", "partial_band", "last_offset_confirmed", "pages_received", "diagnostics")}
    summary.update({"candidates_count": len(payload["candidates"]), "review_count": len(payload["review"]), "trash_rows": len(payload["memory"]["trash"]), "yahoo_requests": bp.STATS.get("yahoo_requests", 0), "yahoo_pauses": bp.STATS.get("yahoo_pauses", 0), "yahoo_wait_seconds": bp.STATS.get("yahoo_wait_seconds", 0), "yahoo_circuit_open": bool(bp.yahoo_circuit_is_open())})
    (output / "universe_manifest.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    LOG.info("Univers commun %s : statut=%s, %d titres prioritaires, %d à vérifier", summary["generation_id"], summary["discovery_status"], summary["candidates_count"], summary["review_count"])
    return 0 if (payload["candidates"] or payload["review"]) else 1

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline_data"))
    parser.add_argument("--max-runtime", type=int, default=170)
    parser.add_argument("--reset-universe", action="store_true")
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--total-shards", type=int, default=1)
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--universe-file", type=Path, default=None)
    args = parser.parse_args()
    bp.STATS = {}
    bp.DRY_RUN = False
    bp.YAHOO_CIRCUIT_OPEN = bp.yahoo_circuit_is_open()
    bp.SCREENER_INCOMPLETE = False
    global YAHOO_CIRCUIT_OPEN, NEWS_FETCH_FAILED
    YAHOO_CIRCUIT_OPEN = False
    NEWS_FETCH_FAILED = set()
    bp.DEADLINE = time.monotonic() + args.max_runtime * 60 - bp.CFG.safety_seconds
    bp._purge_parquet_cache()
    output = args.output_dir
    if args.discover_only:
        output.mkdir(parents=True, exist_ok=True)
        return run_discovery(args, output)
    (output / "histories").mkdir(parents=True, exist_ok=True)
    (output / "histories_secondary").mkdir(parents=True, exist_ok=True)
    metadata_path = output / "metadata.json"
    if args.universe_file is None and args.total_shards > 1:
        LOG.error("--universe-file est obligatoire en collecte répartie : aucune découverte de secours n'est lancée par les shards")
        return 2
    if args.universe_file is not None:
        try:
            universe = bp.read_universe_file(args.universe_file)
        except ValueError as exc:
            LOG.error("%s : arrêt de la collecte sans découverte de secours", exc)
            return 2
        tickers_from_state, cursor, state = bp.load_shard_universe(universe, args.shard, args.total_shards)
    else:
        universe = None
        tickers_from_state, cursor, state = bp.load_scan_universe(force_reset=args.reset_universe)
    if not tickers_from_state or not state:
        LOG.error("Aucun ticker disponible pour ce shard ; aucun second run ne sera déclenché")
        return 1
    original_primary = list(dict.fromkeys(str(x).upper() for x in state.get("candidats", [])))
    original_primary = _shard_filter(original_primary, args.shard, args.total_shards)
    active_trash = bp._active_trash_tickers()
    primary = [symbol for symbol in original_primary if symbol not in active_trash]
    cursor = sum(1 for symbol in original_primary[:max(0, int(cursor))] if symbol not in active_trash)
    state["candidats"] = primary
    secondary = []
    secondary_reasons = {}
    state["candidats_secondaires"] = []
    state["raisons_secondaires"] = {}
    _set_universe_membership(primary, secondary, secondary_reasons, review=state.get("a_verifier", []), trash=active_trash)
    cursor = max(0, min(int(cursor), len(primary)))
    primary_retries = list(dict.fromkeys(str(x).upper() for x in state.get("a_reessayer", []) if str(x).upper() in set(primary)))
    history_retry = state.get("history_retry", {}) if isinstance(state.get("history_retry"), dict) else {}
    primary_retries_due = [sym for sym in primary_retries if bp.retry_is_due(history_retry.get(sym))]
    deferred_retries = [sym for sym in primary_retries if sym not in set(primary_retries_due)]
    secondary_cursor = max(0, min(int(state.get("curseur_secondaire", 0)), len(secondary)))
    secondary_retries = list(dict.fromkeys(str(x).upper() for x in state.get("a_reessayer_secondaire", []) if str(x).upper() in set(secondary)))
    if cursor < len(primary) or primary_retries:
        phase = "primary"
        phase_retries = primary_retries_due
        phase_cursor = cursor
        phase_universe = primary
    elif secondary:
        phase = "secondary"
        phase_retries = secondary_retries
        phase_cursor = secondary_cursor
        phase_universe = secondary
    else:
        phase = "complete"
        phase_retries = []
        phase_cursor = 0
        phase_universe = []
    if not phase_universe and phase != "complete":
        LOG.error("Aucun titre à collecter dans la phase %s", phase)
        return 1
    remaining = phase_universe[phase_cursor:]
    retry_set = set(phase_retries)
    tickers = list(dict.fromkeys(phase_retries + remaining))
    LOG.info("Phase %s : %d titres à traiter (%d reprises, %d nouveaux). Prioritaires=%d, réserve=%d", phase, len(tickers), len(phase_retries), len(remaining), len(primary), len(secondary))
    batch_size = max(1, min(bp.CFG.batch_size, 50))
    attempted_total = valid_total = 0
    volume_quality_rejected = 0
    failed = list(deferred_retries)
    processed_symbols = []
    primary_processed_this_run = 0
    secondary_processed_this_run = 0
    errors = {}
    new_processed_total = 0
    next_cursor = cursor
    next_secondary_cursor = secondary_cursor
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        metadata = {}
    for offset in range(0, len(tickers), batch_size):
        if time.monotonic() >= bp.DEADLINE or bp.yahoo_circuit_is_open():
            failed.extend(tickers[offset:])
            break
        batch = tickers[offset:offset + batch_size]
        histories, missing, attempted = bp.download_histories(batch)
        processed_symbols.extend(batch)
        if phase == "primary":
            primary_processed_this_run += len(batch)
        else:
            secondary_processed_this_run += len(batch)
        attempted_total += attempted
        failed.extend(missing)
        history_items = list(histories.items())
        volume_trash_updates = {}
        for history_index, (symbol, history) in enumerate(history_items):
            if time.monotonic() >= bp.DEADLINE or bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                failed.extend(sym for sym, _ in history_items[history_index:])
                break
            if phase == "secondary":
                valid_total += 1
                continue
            try:
                coverage = bp.history_volume_coverage(history, lookback=60)
                if coverage < bp.CFG.min_active_volume_ratio:
                    volume_quality_rejected += 1
                    volume_trash_updates[symbol] = ("regularite_volume_sous_seuil", "")
                    LOG.info("Historique prioritaire non transmis au scanner %s : volume présent sur %.1f%% des 60 dernières séances", symbol, coverage * 100)
                    continue
                valid_total += 1
                indicators = bp.indicators(history)
                if not indicators:
                    continue
                score, _ = bp.technical_score(indicators)
                if score < bp.CFG.score_min:
                    continue
                fundamentals_failed = False
                fundamentals_enriched = False
                try:
                    fundamentals = bp.get_fundamental_info(symbol)
                    cached_isin = bp.get_cached_isin(symbol)
                    if cached_isin:
                        fundamentals["isin"] = cached_isin
                        fundamentals["isin_source"] = bp.get_cached_isin_source(symbol)
                        if not fundamentals.get("longBusinessSummary") or not fundamentals.get("sector"):
                            profile = extra_sources.fetch_aandelenpagina_profile(cached_isin)
                            if profile:
                                summary = profile.get("business_description") or profile.get("description")
                                sector = profile.get("sector")
                                industry = profile.get("industry")
                                if summary and not fundamentals.get("longBusinessSummary"):
                                    fundamentals["longBusinessSummary"] = str(summary)
                                if sector and not fundamentals.get("sector"):
                                    fundamentals["sector"] = str(sector)
                                if industry and not fundamentals.get("industry"):
                                    fundamentals["industry"] = str(industry)
                                fundamentals["external_profile_source"] = "aandelenpagina.nl"
                                fundamentals["external_profile_attribution"] = "Aandelenpagina.nl"
                                if profile.get("sources"):
                                    fundamentals["external_profile_sources"] = profile["sources"]
                                if profile.get("source_url"):
                                    fundamentals["external_profile_url"] = profile["source_url"]
                                fundamentals_enriched = True
                except Exception as exc:
                    LOG.exception("Fondamentaux indisponibles pour %s", symbol)
                    fundamentals = {}
                    fundamentals_failed = True
                    if bp.is_yahoo_rate_limit_error(exc):
                        bp.open_yahoo_circuit(f"fondamentaux {symbol}: {type(exc).__name__}: {exc}")
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    failed.extend(sym for sym, _ in history_items[history_index:])
                    break
                if fundamentals_enriched:
                    try:
                        bp._save_fundamental_cache(symbol, fundamentals)
                    except Exception:
                        LOG.debug("Enregistrement du profil enrichi impossible pour %s", symbol)
                company_name = str(fundamentals.get("longName") or fundamentals.get("shortName") or "")
                news = fetch_news(symbol, company_name)
                metadata[symbol] = {"fundamentals": fundamentals, "news": news}
                if fundamentals_failed:
                    failed.append(symbol)
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    failed.extend(sym for sym, _ in history_items[history_index + 1:])
                    break
            except Exception:
                errors["serialize_or_enrich"] = errors.get("serialize_or_enrich", 0) + 1
                failed.append(symbol)
                LOG.exception("Préparation des données impossible pour %s", symbol)
        bp._record_trash_many(volume_trash_updates)
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
        new_processed_in_batch = sum(1 for symbol in batch if symbol not in retry_set)
        new_processed_total += new_processed_in_batch
        if phase == "primary":
            next_cursor = min(len(primary), cursor + new_processed_total)
            bp.save_scan_progress(state, next_cursor, list(dict.fromkeys(failed)), secondary_cursor=secondary_cursor, secondary_retry_tickers=secondary_retries)
        else:
            next_secondary_cursor = min(len(secondary), secondary_cursor + new_processed_total)
            bp.save_scan_progress(state, len(primary), primary_retries, secondary_cursor=next_secondary_cursor, secondary_retry_tickers=list(dict.fromkeys(failed)))
        LOG.info("Phase %s : %d/%d titres parcourus | %d historiques reçus", phase, len(processed_symbols), len(tickers), valid_total)
        if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
            failed.extend(tickers[offset + len(batch):])
            LOG.error("Coupe-circuit Yahoo activé : arrêt propre, les titres restants seront repris")
            break
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset + len(batch):])
            LOG.warning("Deadline atteinte après sauvegarde du lot : arrêt propre")
            break
    if phase == "primary":
        failed_now = set(failed)
        for sym in dict.fromkeys(processed_symbols):
            if sym in failed_now:
                bp.retry_register(history_retry, sym, "historique_indisponible")
            else:
                history_retry.pop(sym, None)
        state["history_retry"] = {sym: info for sym, info in history_retry.items() if sym in failed_now}
    review_queue = list(dict.fromkeys(str(x).upper() for x in state.get("a_verifier", []) if str(x).strip()))
    review_queue = _shard_filter(review_queue, args.shard, args.total_shards)
    review_limit = max(1, int(os.getenv("VERIFICATION_MAX_PAR_RUN", "500")))
    review_retry = state.get("review_retry", {}) if isinstance(state.get("review_retry"), dict) else {}
    review_due = [sym for sym in review_queue if bp.retry_is_due(review_retry.get(sym))]
    review_batch = review_due[:review_limit]
    review_promoted, review_unresolved, review_checked, review_rejected, review_incomplete = verify_review_tickers(review_batch, review_limit)
    review_attempts = state.get("review_attempts", {}) if isinstance(state.get("review_attempts"), dict) else {}
    new_unresolved = []
    for sym in review_unresolved:
        if sym in review_incomplete:
            review_attempts[sym] = bp.retry_register(review_retry, sym, "donnees_incompletes")
        new_unresolved.append(sym)
    for sym in set(review_batch) - set(review_unresolved):
        review_retry.pop(sym, None)
        review_attempts.pop(sym, None)
    batch_set = set(review_batch)
    state["a_verifier"] = list(dict.fromkeys([sym for sym in review_queue if sym not in batch_set] + new_unresolved))
    pending = set(state["a_verifier"])
    state["review_retry"] = {sym: info for sym, info in review_retry.items() if sym in pending}
    state["review_attempts"] = {sym: n for sym, n in review_attempts.items() if sym in pending}
    if review_promoted:
        state["candidats"] = list(dict.fromkeys([str(x).upper() for x in state.get("candidats", [])] + review_promoted))
    state["verification_stats"] = {"dans_file_au_debut": len(review_queue), "verifies_ce_run": review_checked, "promus_ce_run": len(review_promoted), "rejetes_confirmes_ce_run": review_rejected, "restants": len(state["a_verifier"]), "incomplete_responses": len(review_incomplete), "reessais_differes": len(state["review_retry"]), "en_attente_de_delai": len(review_queue) - len(review_due)}
    LOG.info("Vérification des titres inconnus : %d dans la file, %d contrôlés, %d promus, %d rejets confirmés, %d encore en attente (dont %d en délai de nouvelle tentative)", len(review_queue), review_checked, len(review_promoted), review_rejected, len(state["a_verifier"]), len(review_queue) - len(review_due))
    if phase == "primary" and next_cursor >= len(primary) and not failed and secondary and time.monotonic() < bp.DEADLINE and not bp.yahoo_circuit_is_open():
        phase = "secondary"
        secondary_queue = list(dict.fromkeys(secondary_retries + secondary[secondary_cursor:]))
        secondary_retry_set = set(secondary_retries)
        secondary_new_processed = 0
        failed = []
        LOG.info("Tous les titres prioritaires sont mémorisés : démarrage de la réserve (%d titres)", len(secondary_queue))
        for offset in range(0, len(secondary_queue), batch_size):
            if time.monotonic() >= bp.DEADLINE or bp.yahoo_circuit_is_open():
                failed.extend(secondary_queue[offset:])
                break
            batch = secondary_queue[offset:offset + batch_size]
            histories, missing, attempted = bp.download_histories(batch)
            processed_symbols.extend(batch)
            secondary_processed_this_run += len(batch)
            attempted_total += attempted
            valid_total += len(histories)
            failed.extend(missing)
            secondary_new_processed += sum(1 for symbol in batch if symbol not in secondary_retry_set)
            next_secondary_cursor = min(len(secondary), secondary_cursor + secondary_new_processed)
            bp.save_scan_progress(state, len(primary), [], secondary_cursor=next_secondary_cursor, secondary_retry_tickers=list(dict.fromkeys(failed)))
            LOG.info("Réserve : %d/%d titres parcourus | %d historiques reçus", len(processed_symbols) - primary_processed_this_run, len(secondary_queue), len(histories))
            if bp.yahoo_circuit_is_open():
                failed.extend(secondary_queue[offset + len(batch):])
                break
            if time.monotonic() >= bp.DEADLINE:
                failed.extend(secondary_queue[offset + len(batch):])
                break
    failed = list(dict.fromkeys(failed))
    primary_complete = next_cursor >= len(primary) and not (failed if phase == "primary" else primary_retries)
    if phase in {"secondary", "complete"}:
        primary_complete = cursor >= len(primary) and not primary_retries
    primary_histories, secondary_histories, metadata_count, duplicate_isin_excluded = export_cumulative_cache(output)
    conn = bp.cache_connection()
    try:
        primary_cached = conn.execute("SELECT COUNT(*) FROM histories h JOIN universe_membership u ON u.ticker=h.ticker WHERE u.tier='primary'").fetchone()[0]
        primary_histories_needing_refresh = conn.execute("SELECT COUNT(*) FROM histories h JOIN universe_membership u ON u.ticker=h.ticker WHERE u.tier='primary' AND h.fetched_at < ?", (time.time() - bp.HISTORY_REFRESH_HOURS * 3600,)).fetchone()[0]
    finally:
        conn.close()
    manifest = {"created_at": bp.now().isoformat(), "source_workflow": "Bourse Pepites Memoire", "collection_phase": phase, "tickers_requested": len(primary), "tickers_processed": int(primary_cached), "tickers_processed_this_run": primary_processed_this_run, "secondary_processed_this_run": secondary_processed_this_run, "universe_total": len(primary), "histories_available": primary_histories, "primary_histories_cached": int(primary_cached), "primary_histories_needing_refresh": int(primary_histories_needing_refresh), "history_archive_retention_days": None, "history_storage": "sqlite_permanent_incremental", "history_initial_period": "2y", "history_refresh_hours": bp.HISTORY_REFRESH_HOURS, "collection_complete": bool(primary_complete), "primary_collection_complete": bool(primary_complete), "secondary_tickers_requested": len(secondary), "secondary_tickers_processed": next_secondary_cursor, "secondary_histories_available": secondary_histories, "secondary_collection_complete": bool(next_secondary_cursor >= len(secondary) and not (failed if phase == "secondary" else secondary_retries)), "pending_or_unavailable": max(0, len(primary) - int(primary_cached)), "metadata_available": metadata_count, "failed_or_pending": len(failed), "failed_primary": len(failed) if phase == "primary" else len(primary_retries), "failed_secondary": len(failed) if phase == "secondary" else len(secondary_retries), "history_cache_hits": bp.STATS.get("history_cache_hits", 0), "fundamental_cache_hits": bp.STATS.get("fundamental_cache_hits", 0), "news_cache_hits": bp.STATS.get("news_cache_hits", 0), "yahoo_calls_allowed": not bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN), "yahoo_circuit_open": bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN), "screener_diagnostics": state.get("screener_diagnostics", bp.SCREENER_DIAGNOSTICS), "screener_review_count": len(state.get("a_verifier", [])), "screener_review_symbols": state.get("a_verifier", []), "review_verification": state.get("verification_stats", {}), "verification_stats": state.get("verification_stats", {}), "secondary_rejection_reasons": state.get("raisons_secondaires", {}), "duplicate_isin_excluded": duplicate_isin_excluded, "history_volume_coverage_min": bp.CFG.min_active_volume_ratio, "history_volume_lookback_sessions": 60, "volume_quality_rejected_this_run": volume_quality_rejected, "cumulative_cache_export": True, "scanner_uses_secondary": False}
    manifest.update({"shard": args.shard, "total_shards": args.total_shards, "universe_generation_id": state.get("universe_generation_id"), "universe_discovery_status": state.get("universe_discovery_status"), "universe_complete": state.get("universe_discovery_status") == "complete", "review_retry_pending": len(state.get("review_retry", {})), "history_retry_pending": len(state.get("history_retry", {})), "yahoo_requests": bp.STATS.get("yahoo_requests", 0), "yahoo_pauses": bp.STATS.get("yahoo_pauses", 0), "yahoo_wait_seconds": bp.STATS.get("yahoo_wait_seconds", 0)})
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if phase == "primary":
        bp.save_scan_progress(state, next_cursor, failed, secondary_cursor=secondary_cursor, secondary_retry_tickers=secondary_retries, review_attempts=state.get("review_attempts"))
    elif phase == "secondary":
        bp.save_scan_progress(state, len(primary), primary_retries, secondary_cursor=next_secondary_cursor, secondary_retry_tickers=failed, review_attempts=state.get("review_attempts"))
    else:
        bp.save_scan_progress(state, len(primary), primary_retries, secondary_cursor=len(secondary), secondary_retry_tickers=secondary_retries, review_attempts=state.get("review_attempts"))
    if args.shard == 0:
        try:
            from suivi import actualiser_suivi
            actualiser_suivi(cache_db=bp.CACHE_FILE)
        except Exception as exc:
            LOG.warning("Actualisation des positions suivies indisponible (%s)", type(exc).__name__)
        try:
            from suivi import enregistrer_collecte
            enregistrer_collecte(bp.now().isoformat())
        except Exception as exc:
            LOG.warning("Enregistrement de la date de collecte indisponible (%s)", type(exc).__name__)
    LOG.info("Artefact cumulatif : %d historiques prioritaires, %d historiques secondaires, %d fiches fondamentales/actualités ; phase=%s ; reprises=%d", primary_histories, secondary_histories, metadata_count, phase, len(failed))
    return 0 if primary_histories > 0 else 1

if __name__ == "__main__":
    raise SystemExit(main())