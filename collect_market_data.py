#!/usr/bin/env python3
"""Run 1 : collecte Yahoo uniquement et produit l'artefact consommé offline au run 2."""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

import agents_bourse as bp

LOG = logging.getLogger("collect_market_data")
YAHOO_CIRCUIT_OPEN = False
NEWS_FETCH_FAILED: set[str] = set()


def safe_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", symbol)


def _cached_news(symbol: str) -> list[dict] | None:
    """Lit les actualités mises en cache pour éviter de redemander Yahoo à chaque run."""
    conn = bp.cache_connection()
    try:
        row = conn.execute(
            "SELECT fetched_at, payload FROM news WHERE ticker = ?", (symbol,)
        ).fetchone()
        if not row or time.time() - float(row[0]) > bp.CACHE_TTL_HOURS * 3600:
            return None
        value = json.loads(row[1])
        return value if isinstance(value, list) else None
    except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
        return None
    finally:
        conn.close()


def _save_news_cache(symbol: str, articles: list[dict]) -> None:
    conn = bp.cache_connection()
    try:
        conn.execute(
            "INSERT INTO news(ticker, fetched_at, payload) VALUES(?, ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload",
            (symbol, time.time(), json.dumps(articles, ensure_ascii=False, default=str)),
        )
        conn.commit()
    except sqlite3.Error as exc:
        LOG.debug("Cache actualités indisponible %s (%s)", symbol, type(exc).__name__)
    finally:
        conn.close()


def fetch_news(symbol: str) -> list[dict]:
    """Actualités Yahoo avec cache durable et arrêt immédiat en cas de rate-limit."""
    global YAHOO_CIRCUIT_OPEN
    cached = _cached_news(symbol)
    if cached is not None:
        bp.count("news_cache_hits")
        return cached
    if YAHOO_CIRCUIT_OPEN or bp.YAHOO_CIRCUIT_OPEN:
        return []
    try:
        raw = yf.Ticker(symbol).news or []
    except Exception as exc:
        NEWS_FETCH_FAILED.add(symbol)
        LOG.warning("Actualités indisponibles pour %s (%s)", symbol, type(exc).__name__)
        if bp.is_yahoo_rate_limit_error(exc):
            YAHOO_CIRCUIT_OPEN = True
            bp.YAHOO_CIRCUIT_OPEN = True
            LOG.error("Limitation/refus Yahoo détecté pendant les actualités : arrêt de l'enrichissement")
        return []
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
        result.append({
            "title": str(title),
            "summary": str(content.get("summary") or item.get("summary") or ""),
            "providerPublishTime": float(published or time.time()),
            "publisher": str(provider.get("displayName") or item.get("publisher") or ""),
            "url": str(canonical.get("url") or item.get("link") or ""),
        })
    _save_news_cache(symbol, result)
    return result


def select_collection_universe(
    state: dict, cursor: int, retry_limit: int = 200
) -> tuple[list[str], set[str], list[str]]:
    """Priorise quelques reprises sans affamer les nouveaux candidats."""
    candidates = [str(x).upper() for x in state.get("candidats", [])]
    cursor = max(0, min(int(cursor), len(candidates)))
    already_scanned = set(candidates[:cursor])
    retries = list(dict.fromkeys(
        str(x).upper() for x in state.get("a_reessayer", [])
        if str(x).strip() and str(x).upper() in already_scanned
    ))
    selected_retries = retries[:max(0, retry_limit)]
    remaining_retries = retries[len(selected_retries):]
    pending_new = candidates[cursor:]
    ordered = list(dict.fromkeys(selected_retries + pending_new))
    return ordered, set(retries), remaining_retries


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline_data"))
    parser.add_argument("--max-runtime", type=int, default=55)
    args = parser.parse_args()

    bp.STATS = {}
    bp.DRY_RUN = False
    bp.YAHOO_CIRCUIT_OPEN = False
    bp.SCREENER_INCOMPLETE = False
    global YAHOO_CIRCUIT_OPEN, NEWS_FETCH_FAILED
    YAHOO_CIRCUIT_OPEN = False
    NEWS_FETCH_FAILED = set()
    bp.DEADLINE = time.monotonic() + args.max_runtime * 60 - bp.CFG.safety_seconds
    output = args.output_dir
    histories_dir = output / "histories"
    histories_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = output / "metadata.json"
    try:
        metadata: dict[str, dict] = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        metadata = {}

    tickers_from_state, cursor, state = bp.load_scan_universe()
    if not tickers_from_state or not state:
        LOG.error("Le screener n'a fourni aucun ticker ; aucun second run ne sera déclenché")
        return 1

    # Un lot externe = un point de reprise. On limite les reprises prioritaires
    # afin qu'une longue file d'échecs ne bloque pas les nouveaux titres.
    batch_size = max(100, min(bp.CFG.batch_size * 20, 1000))
    retry_limit = min(200, max(50, batch_size // 5))
    tickers, retry_symbols, unselected_retries = select_collection_universe(
        state, cursor, retry_limit=retry_limit
    )
    # Le second workflow mémorise 24 h les rejets déterministes. Le premier
    # workflow ne redemande ni historique ni enrichissement pendant cette période.
    rejected_memory = bp.load_rejection_memory()
    rejected_symbols = set(rejected_memory)
    skipped_retries = [symbol for symbol in tickers if symbol in rejected_symbols and symbol in retry_symbols]
    skipped_new = [symbol for symbol in tickers if symbol in rejected_symbols and symbol not in retry_symbols]
    if rejected_symbols:
        tickers = [symbol for symbol in tickers if symbol not in rejected_symbols]
        unselected_retries = [symbol for symbol in unselected_retries if symbol not in rejected_symbols]
        retry_symbols.difference_update(rejected_symbols)
        LOG.info(
            "Mémoire rejets 24 h : %d titres ignorés (%d reprises, %d nouveaux), historiques non retéléchargés",
            len(skipped_retries) + len(skipped_new), len(skipped_retries), len(skipped_new),
        )
    LOG.info(
        "File de collecte : %d reprises prioritaires max, %d nouveaux/à venir, %d reprises reportées",
        min(len(retry_symbols), retry_limit),
        max(0, len(tickers) - min(len(retry_symbols), retry_limit)),
        len(unselected_retries),
    )
    attempted_total = valid_total = 0
    failed: list[str] = list(unselected_retries)
    processed_symbols: list[str] = []
    errors: dict[str, int] = {}
    new_processed_total = 0
    next_cursor = min(len(state.get("candidats", [])), cursor + len(skipped_new))

    for offset in range(0, len(tickers), batch_size):
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset:])
            break
        batch = tickers[offset:offset + batch_size]
        histories, missing, attempted = bp.download_histories(batch)
        processed_symbols.extend(batch)
        attempted_total += attempted
        failed.extend(missing)
        history_items = list(histories.items())
        for history_index, (symbol, history) in enumerate(history_items):
            if time.monotonic() >= bp.DEADLINE or bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                # Les historiques de ce lot sont déjà en cache SQLite ; on les
                # remet en file pour compléter l'enrichissement au prochain run.
                failed.extend(sym for sym, _ in history_items[history_index:])
                break
            try:
                history.to_csv(histories_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                valid_total += 1
                ind = bp.indicators(history)
                if not ind:
                    continue
                score, _ = bp.technical_score(ind)
                # Les appels plus coûteux (fondamentaux et presse) ne sont faits
                # que pour les titres ayant déjà franchi le premier filtre technique.
                if score < bp.CFG.score_min:
                    continue
                fundamentals_failed = False
                try:
                    # Utilise le cache SQLite TTL au lieu de contourner le cache.
                    fundamentals = bp.get_fundamental_info(symbol)
                except Exception as exc:
                    LOG.warning("Fondamentaux indisponibles %s (%s)", symbol, type(exc).__name__)
                    fundamentals = {}
                    fundamentals_failed = True
                    if bp.is_yahoo_rate_limit_error(exc):
                        bp.YAHOO_CIRCUIT_OPEN = True
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    failed.extend(sym for sym, _ in history_items[history_index:])
                    break
                news = fetch_news(symbol)
                metadata[symbol] = {"fundamentals": fundamentals, "news": news}
                if fundamentals_failed or symbol in NEWS_FETCH_FAILED:
                    failed.append(symbol)
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    failed.extend(sym for sym, _ in history_items[history_index:])
                    break
            except Exception as exc:
                errors["serialize_or_enrich"] = errors.get("serialize_or_enrich", 0) + 1
                failed.append(symbol)
                LOG.warning("Préparation des données impossible %s (%s)", symbol, type(exc).__name__)
        # Point de reprise durable après chaque lot : historiques déjà présents
        # dans SQLite/cache et métadonnées sérialisées avant de passer au suivant.
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
        # Ne compter que les nouveaux candidats du lot courant.
        # processed_symbols contient tous les lots précédents : le réutiliser
        # ici ferait recompter les mêmes titres à chaque checkpoint.
        new_processed_in_batch = sum(1 for symbol in batch if symbol not in retry_symbols)
        new_processed_total += new_processed_in_batch
        next_cursor = min(
            len(state.get("candidats", [])),
            cursor + len(skipped_new) + new_processed_total,
        )
        # Les titres non encore traités restent dans candidats[cursor:] ;
        # a_reessayer ne doit contenir que les vrais échecs, sinon le curseur
        # ne progresserait jamais au prochain lancement.
        bp.save_scan_progress(state, next_cursor, list(dict.fromkeys(failed)))
        LOG.info("Collecte : %d/%d titres traités | %d historiques", len(processed_symbols), len(tickers), valid_total)
        if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
            LOG.error("Coupe-circuit Yahoo activé : arrêt propre, les titres restants seront repris")
            failed.extend(tickers[offset + len(batch):])
            break
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset + len(batch):])
            LOG.warning("Deadline atteinte après sauvegarde du lot : arrêt propre")
            break

    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
    manifest = {
        "created_at": bp.now().isoformat(),
        "source_workflow": "Bourse Pepites Memoire",
        "tickers_requested": len(tickers),
        "tickers_processed": len(processed_symbols),
        "histories_available": valid_total,
        "metadata_available": len(metadata),
        "failed_or_pending": len(set(failed)),
        "history_cache_hits": bp.STATS.get("history_cache_hits", 0),
        "fundamental_cache_hits": bp.STATS.get("fundamental_cache_hits", 0),
        "news_cache_hits": bp.STATS.get("news_cache_hits", 0),
        "rejection_memory_skipped_24h": len(skipped_retries) + len(skipped_new),
        "yahoo_calls_allowed": True,
        "yahoo_circuit_open": bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN),
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Le dernier checkpoint est déjà publié lot par lot ; on finalise ici les
    # échecs et titres restés en attente à l'approche de la deadline.
    bp.save_scan_progress(state, next_cursor, list(dict.fromkeys(failed)))
    # La mise à jour des positions suivies est déplacée ici : c'est encore le
    # premier run, seul autorisé à interroger Yahoo Finance.
    try:
        from suivi import actualiser_suivi
        actualiser_suivi()
    except Exception as exc:
        LOG.warning("Actualisation des positions suivies indisponible (%s)", type(exc).__name__)
    try:
        from suivi import enregistrer_collecte
        enregistrer_collecte(bp.now().isoformat())
    except Exception as exc:
        LOG.warning("Enregistrement de la date de collecte indisponible (%s)", type(exc).__name__)
    LOG.info(
        "Cache utilisé : %d historiques, %d fondamentaux, %d actualités",
        bp.STATS.get("history_cache_hits", 0),
        bp.STATS.get("fundamental_cache_hits", 0),
        bp.STATS.get("news_cache_hits", 0),
    )
    LOG.info("Artefact prêt : %d historiques, %d fiches presse/fondamentaux, %d échecs/reprises",
             valid_total, len(metadata), len(set(failed)))
    # Un artefact partiel est utile pour la reprise mais ne doit pas déclencher
    # le scanner si aucun historique n'a été obtenu.
    return 0 if valid_total else 1


if __name__ == "__main__":
    raise SystemExit(main())
