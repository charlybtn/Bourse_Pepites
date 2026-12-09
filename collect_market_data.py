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
    state: dict, cursor: int, retry_limit: int | None = None
) -> tuple[list[str], set[str], list[str]]:
    """Priorise quelques reprises sans affamer les nouveaux candidats."""
    candidates = [str(x).upper() for x in state.get("candidats", [])]
    cursor = max(0, min(int(cursor), len(candidates)))
    already_scanned = set(candidates[:cursor])
    retries = list(dict.fromkeys(
        str(x).upper() for x in state.get("a_reessayer", [])
        if str(x).strip() and str(x).upper() in already_scanned
    ))
    limit = len(retries) if retry_limit is None else max(0, retry_limit)
    selected_retries = retries[:limit]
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

    # Traiter toute la file restante, sans plafond arbitraire sur les reprises.
    # La limite réelle est la durée du job ; chaque lot est checkpointé.
    batch_size = max(100, min(bp.CFG.batch_size * 20, 1000))
    tickers, retry_symbols, unselected_retries = select_collection_universe(
        state, cursor, retry_limit=None
    )
    LOG.info(
        "File de collecte : %d titres à retenter, %d nouveaux/à venir ; %d titres au total",
        len(retry_symbols), max(0, len(tickers) - len(retry_symbols)), len(tickers),
    )
    attempted_total = valid_total = 0
    failed: list[str] = list(unselected_retries)
    processed_symbols: list[str] = []
    errors: dict[str, int] = {}
    new_processed_total = 0
    next_cursor = min(len(state.get("candidats", [])), cursor)

    for offset in range(0, len(tickers), batch_size):
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset:])
            break
        batch = tickers[offset:offset + batch_size]
        # La mémoire de rejets du scanner ne filtre jamais la collecte :
        # un titre rejeté par le scoring doit tout de même être historisé.
        collect_batch = batch
        histories, missing, attempted = bp.download_histories(collect_batch)
        processed_symbols.extend(collect_batch)
        attempted_total += attempted
        failed.extend(missing)
        history_items = list(histories.items())
        for history_index, (symbol, history) in enumerate(history_items):
            if time.monotonic() >= bp.DEADLINE:
                # Les historiques de ce lot sont déjà en cache SQLite ; on les
                # remet en file pour compléter l'enrichissement au prochain run.
                failed.extend(sym for sym, _ in history_items[history_index:])
                break
            try:
                history.to_csv(histories_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                valid_total += 1
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    continue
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
                    continue
                news = fetch_news(symbol)
                metadata[symbol] = {"fundamentals": fundamentals, "news": news}
                # L'enrichissement est secondaire : son échec ne remet pas
                # en cause la disponibilité de l'historique déjà sauvegardé.
            except Exception as exc:
                errors["serialize_or_enrich"] = errors.get("serialize_or_enrich", 0) + 1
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
            cursor + new_processed_total,
        )
        # Les titres non encore traités restent dans candidats[cursor:] ;
        # a_reessayer ne doit contenir que les vrais échecs, sinon le curseur
        # ne progresserait jamais au prochain lancement.
        bp.save_scan_progress(
            state, next_cursor,
            list(dict.fromkeys(failed)),
        )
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

    # Reconstruire l'artefact depuis TOUT le cache SQLite, pas uniquement depuis
    # les historiques téléchargés pendant cette exécution.
    import pickle
    conn = bp.cache_connection()
    exported: list[str] = []
    statuses: dict[str, str] = {}
    cumulative_metadata: dict[str, dict] = {}
    try:
        candidates = list(dict.fromkeys(str(x).upper() for x in state.get("candidats", [])))
        for symbol in candidates:
            fundamental_row = conn.execute(
                "SELECT payload FROM fundamentals WHERE ticker = ?", (symbol,)
            ).fetchone()
            news_row = conn.execute(
                "SELECT payload FROM news WHERE ticker = ?", (symbol,)
            ).fetchone()
            try:
                fundamentals_payload = json.loads(fundamental_row[0]) if fundamental_row else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                fundamentals_payload = {}
            try:
                news_payload = json.loads(news_row[0]) if news_row else []
            except (TypeError, ValueError, json.JSONDecodeError):
                news_payload = []
            cumulative_metadata[symbol] = {
                "fundamentals": fundamentals_payload if isinstance(fundamentals_payload, dict) else {},
                "news": news_payload if isinstance(news_payload, list) else [],
            }
            row = conn.execute(
                "SELECT payload FROM histories WHERE ticker = ?", (symbol,)
            ).fetchone()
            if row:
                try:
                    history = bp.clean_history(pickle.loads(row[0]))
                    if len(history) >= 210:
                        history.to_csv(
                            histories_dir / f"{safe_symbol(symbol)}.csv.gz",
                            compression="gzip",
                        )
                        exported.append(symbol)
                        statuses[symbol] = "history_available"
                        continue
                except Exception as exc:
                    LOG.warning("Historique en cache illisible %s (%s)", symbol, type(exc).__name__)
            statuses[symbol] = "pending_or_unavailable"
    finally:
        conn.close()

    metadata_path.write_text(
        json.dumps(cumulative_metadata, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    pending = sorted(set(candidates) - set(exported))
    retry_set = set(failed)
    collection_complete = (
        len(exported) == len(candidates)
        and next_cursor >= len(candidates)
        and not pending
        and not retry_set
    )
    (output / "ticker_status.json").write_text(
        json.dumps(
            {"total": len(candidates), "history_available": len(exported),
             "pending_or_unavailable": pending, "statuses": statuses},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )
    manifest = {
        "created_at": bp.now().isoformat(),
        "source_workflow": "Bourse Pepites Memoire",
        "universe_total": len(candidates),
        "tickers_requested_this_run": len(tickers),
        "tickers_processed_this_run": len(processed_symbols),
        "cursor": next_cursor,
        "histories_available": len(exported),
        "pending_or_unavailable": len(pending),
        "failed_or_pending_this_run": len(retry_set),
        "collection_complete": collection_complete,
        "metadata_available": len(metadata),
        "history_cache_hits": bp.STATS.get("history_cache_hits", 0),
        "fundamental_cache_hits": bp.STATS.get("fundamental_cache_hits", 0),
        "news_cache_hits": bp.STATS.get("news_cache_hits", 0),
        "yahoo_circuit_open": bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN),
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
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
    LOG.info("Artefact cumulatif : %d/%d historiques ; collecte complète=%s",
             len(exported), len(candidates), collection_complete)
    # Un artefact incomplet peut être archivé pour diagnostic/reprise, mais le
    # workflow du scanner refusera explicitement de le consommer.
    return 0 if exported else 1


if __name__ == "__main__":
    raise SystemExit(main())
