#!/usr/bin/env python3
"""Run 1 : collecte Yahoo uniquement et produit l'artefact consommé offline au run 2."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

import agents_bourse as bp
import market_data_sources as extra_sources

LOG = logging.getLogger("collect_market_data")
YAHOO_CIRCUIT_OPEN = False
NEWS_FETCH_FAILED: set[str] = set()


def safe_symbol(symbol: str) -> str:
    """Uniformise le nom de fichier exporté.

    IMPORTANT : cette fonction est dupliquée dans agents_bourse.py sous le nom
    _safe_symbol et dans suivi.py (_safe_symbol). Si le jeu de caractères
    autorisés change, mettre à jour LES TROIS copies simultanément.
    """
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


def fetch_news(symbol: str, company_name: str = "") -> list[dict]:
    """Actualités Yahoo avec cache durable et arrêt immédiat en cas de rate-limit."""
    global YAHOO_CIRCUIT_OPEN
    cached = _cached_news(symbol)
    if cached is not None:
        bp.count("news_cache_hits")
        return cached
    if YAHOO_CIRCUIT_OPEN or bp.YAHOO_CIRCUIT_OPEN:
        fallback = extra_sources.fetch_gdelt_news(symbol, company_name)
        if fallback:
            bp.count("gdelt_news_fallbacks")
        # Cache négatif inclus : l'absence de nouvelles ne relance pas Yahoo/GDELT
        # à chaque run pour le même titre.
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
        # Cache négatif inclus : les actualités sont facultatives et leur absence
        # ne doit pas relancer Yahoo/GDELT à chaque exécution.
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
        result.append({
            "title": str(title),
            "summary": str(content.get("summary") or item.get("summary") or ""),
            "providerPublishTime": float(published or time.time()),
            "publisher": str(provider.get("displayName") or item.get("publisher") or ""),
            "url": str(canonical.get("url") or item.get("link") or ""),
        })
    if not result:
        result = extra_sources.fetch_gdelt_news(symbol, company_name)
        if result:
            bp.count("gdelt_news_fallbacks")
    _save_news_cache(symbol, result)
    return result


def _set_universe_membership(
    primary: list[str], secondary: list[str], reasons: dict[str, list[str]],
    review: list[str] | None = None, trash: set[str] | None = None,
) -> None:
    """Met à jour les statuts sans effacer l'appartenance ni les historiques conservés."""
    conn = bp.cache_connection()
    now_ts = time.time()
    try:
        # Les anciennes appartenances restent en SQLite, mais ne sont plus
        # exportées si elles ne figurent plus dans l'univers actif.
        conn.execute(
            "UPDATE universe_membership SET tier='archived', updated_at=? "
            "WHERE tier IN ('primary','secondary','review')", (now_ts,)
        )
        conn.executemany(
            "INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'primary', '', ?) "
            "ON CONFLICT(ticker) DO UPDATE SET tier='primary', reason='', updated_at=excluded.updated_at",
            [(symbol, now_ts) for symbol in dict.fromkeys(primary)],
        )
        secondary_rows = [
            (symbol, ",".join(reasons.get(symbol, [])), now_ts)
            for symbol in dict.fromkeys(secondary) if symbol not in set(primary)
        ]
        conn.executemany(
            "INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'secondary', ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET "
            "tier='secondary', reason=excluded.reason, updated_at=excluded.updated_at",
            secondary_rows,
        )
        review_rows = [(symbol, "donnees_inconnues", now_ts)
                       for symbol in dict.fromkeys(review or []) if symbol not in set(primary)]
        conn.executemany(
            "INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'review', ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET tier='review', reason=excluded.reason, updated_at=excluded.updated_at",
            review_rows,
        )
        trash_rows = [(symbol, "rejet_confirme", now_ts) for symbol in (trash or set())]
        conn.executemany(
            "INSERT INTO universe_membership(ticker, tier, reason, updated_at) VALUES(?, 'trash', ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET tier='trash', reason=excluded.reason, updated_at=excluded.updated_at",
            trash_rows,
        )
        conn.commit()
    finally:
        conn.close()



def verify_review_tickers(symbols: list[str], limit: int) -> tuple[list[str], list[str], int, int]:
    """Vérifie un petit segment de titres inconnus sans les confondre avec des rejets.

    Retourne (promus, encore_inconnus, vérifiés, rejetés). Les appels Yahoo
    passent par le temporisateur global et le coupe-circuit déjà utilisés.
    """
    promoted: list[str] = []
    unresolved: list[str] = []
    rejected: dict[str, tuple[str, str]] = {}
    isin_updates: dict[str, tuple[str, str]] = {}
    isin_lookup_updates: dict[tuple[str, str], tuple[str, str, int]] = {}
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
                    isin_lookup_updates[(symbol, exchange)] = ("", "confirmed_missing", 30 * 86400)
                else:
                    unresolved.append(symbol)
                    status = source.replace("referentiel_", "")
                    isin_lookup_updates[(symbol, exchange)] = ("", status, 6 * 3600)
                continue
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
    return list(dict.fromkeys(promoted)), list(dict.fromkeys(unresolved)), checked, len(rejected)

def export_cumulative_cache(output: Path) -> tuple[int, int, int, int]:
    """Exporte séparément les historiques prioritaires et les historiques de réserve."""
    primary_dir = output / "histories"
    secondary_dir = output / "histories_secondary"
    for directory in (primary_dir, secondary_dir):
        directory.mkdir(parents=True, exist_ok=True)
        for old_file in directory.glob("*.csv.gz"):
            old_file.unlink(missing_ok=True)

    conn = bp.cache_connection()
    primary_count = secondary_count = duplicate_history_excluded = 0
    metadata: dict[str, dict] = {}
    try:
        cutoff = time.time() - bp.CACHE_TTL_HOURS * 3600
        # Les historiques sont conservés dans SQLite et exportés cumulativement,
        # indépendamment de la date de leur dernier delta.
        membership = {
            str(symbol): (str(tier), str(reason or ""))
            for symbol, tier, reason in conn.execute(
                "SELECT ticker, tier, reason FROM universe_membership"
            ).fetchall()
        }
        fund_rows = conn.execute(
            "SELECT ticker, payload FROM fundamentals WHERE fetched_at >= ?", (cutoff,)
        ).fetchall()
        fundamentals_by_symbol: dict[str, dict] = {}
        for symbol, payload in fund_rows:
            try:
                info = json.loads(payload)
                if isinstance(info, dict):
                    fundamentals_by_symbol[symbol] = info
                    metadata.setdefault(symbol, {})["fundamentals"] = info
            except (TypeError, ValueError, json.JSONDecodeError):
                pass

        # L'ISIN validé au préfiltre est conservé séparément des fondamentaux.
        for symbol, isin in conn.execute("SELECT ticker, isin FROM isin_registry").fetchall():
            fundamentals_by_symbol.setdefault(symbol, {})["isin"] = isin
        # Un ISIN ne peut apparaître que dans un seul dossier : la cotation
        # prioritaire gagne toujours sur une cotation secondaire.
        best_by_isin: dict[str, tuple[str, tuple[int, float, float, float]]] = {}
        duplicate_symbols: set[str] = set()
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
            rank = (1 if tier == "primary" else 0,
                    1 if info.get("isPrimaryListing") is True else 0,
                    price * volume, market_cap)
            previous = best_by_isin.get(isin)
            if previous is None:
                best_by_isin[isin] = (symbol, rank)
            else:
                duplicate_symbols.add(symbol if rank <= previous[1] else previous[0])
                if rank > previous[1]:
                    best_by_isin[isin] = (symbol, rank)

        rows = conn.execute(
            "SELECT ticker, payload FROM histories ORDER BY ticker",
        )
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
                # La qualité de volume reste un critère de passage au scanner.
                if bp.history_volume_coverage(frame, 60) < bp.CFG.min_active_volume_ratio:
                    continue
                frame.to_csv(primary_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                primary_count += 1
            else:
                # Les titres de réserve sont archivés sans leur appliquer le
                # filtre de régularité qui les a justement envoyés en réserve.
                frame.to_csv(secondary_dir / f"{safe_symbol(symbol)}.csv.gz", compression="gzip")
                secondary_count += 1

        news_rows = conn.execute(
            "SELECT ticker, payload FROM news WHERE fetched_at >= ?", (cutoff,)
        ).fetchall()
        for symbol, payload in news_rows:
            try:
                metadata.setdefault(symbol, {})["news"] = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
    finally:
        conn.close()

    (output / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8"
    )
    return primary_count, secondary_count, len(metadata), duplicate_history_excluded


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline_data"))
    parser.add_argument("--max-runtime", type=int, default=170)
    parser.add_argument(
        "--reset-universe", action="store_true",
        help="Relance le screener pour reconstruire les files prioritaires et secondaires.",
    )
    args = parser.parse_args()

    bp.STATS = {}
    bp.DRY_RUN = False
    bp.YAHOO_CIRCUIT_OPEN = bp.yahoo_circuit_is_open()
    bp.SCREENER_INCOMPLETE = False
    global YAHOO_CIRCUIT_OPEN, NEWS_FETCH_FAILED
    YAHOO_CIRCUIT_OPEN = False
    NEWS_FETCH_FAILED = set()
    bp.DEADLINE = time.monotonic() + args.max_runtime * 60 - bp.CFG.safety_seconds

    output = args.output_dir
    (output / "histories").mkdir(parents=True, exist_ok=True)
    (output / "histories_secondary").mkdir(parents=True, exist_ok=True)
    metadata_path = output / "metadata.json"

    tickers_from_state, cursor, state = bp.load_scan_universe(force_reset=args.reset_universe)
    if not tickers_from_state or not state:
        LOG.error("Le screener n'a fourni aucun ticker ; aucun second run ne sera déclenché")
        return 1

    review_queue = list(dict.fromkeys(str(x).upper() for x in state.get("a_verifier", []) if str(x).strip()))
    review_limit = max(1, int(os.getenv("VERIFICATION_MAX_PAR_RUN", "500")))
    review_batch = review_queue[:review_limit]
    review_promoted, review_unresolved, review_checked, review_rejected = verify_review_tickers(review_batch, review_limit)
    # Les non résolus sont replacés en fin de file : les autres titres obtiennent
    # leur premier contrôle avant qu'un même ticker ne soit retenté.
    state["a_verifier"] = list(dict.fromkeys(review_queue[review_limit:] + review_unresolved))
    if review_promoted:
        state["candidats"] = list(dict.fromkeys(
            [str(x).upper() for x in state.get("candidats", [])] + review_promoted
        ))
    state["verification_stats"] = {
        "dans_file_au_debut": len(review_queue),
        "verifies_ce_run": review_checked,
        "promus_ce_run": len(review_promoted),
        "rejetes_confirmes_ce_run": review_rejected,
        "restants": len(state["a_verifier"]),
    }
    LOG.info(
        "Vérification des titres inconnus : %d dans la file, %d contrôlés, "
        "%d promus, %d rejets confirmés, %d encore en attente",
        len(review_queue), review_checked, len(review_promoted),
        review_rejected, len(state["a_verifier"]),
    )

    original_primary = list(dict.fromkeys(str(x).upper() for x in state.get("candidats", [])))
    active_trash = bp._active_trash_tickers()
    # Une entrée en poubelle (y compris le filtre de régularité historique)
    # est retirée de la file active sans fausser le curseur de reprise.
    primary = [symbol for symbol in original_primary if symbol not in active_trash]
    cursor = sum(1 for symbol in original_primary[:max(0, int(cursor))] if symbol not in active_trash)
    state["candidats"] = primary
    # Les titres hors préfiltre sont désormais stockés dans trash_memory (30 j),
    # sans téléchargement d'historique secondaire. On ignore les anciennes files
    # secondaires héritées des versions précédentes.
    secondary = []
    secondary_reasons: dict[str, list[str]] = {}
    state["candidats_secondaires"] = []
    state["raisons_secondaires"] = {}
    _set_universe_membership(
        primary, secondary, secondary_reasons,
        review=state.get("a_verifier", []), trash=active_trash,
    )

    cursor = max(0, min(int(cursor), len(primary)))
    primary_retries = list(dict.fromkeys(
        str(x).upper() for x in state.get("a_reessayer", [])
        if str(x).upper() in set(primary)
    ))
    secondary_cursor = max(0, min(int(state.get("curseur_secondaire", 0)), len(secondary)))
    secondary_retries = list(dict.fromkeys(
        str(x).upper() for x in state.get("a_reessayer_secondaire", [])
        if str(x).upper() in set(secondary)
    ))

    # Phase 1 : tous les titres ayant passé les préfiltres. La phase 2 ne
    # commence que lorsque la phase 1 est terminée et qu'il ne reste aucun retry.
    if cursor < len(primary) or primary_retries:
        phase = "primary"
        phase_retries = primary_retries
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
    LOG.info(
        "Phase %s : %d titres à traiter (%d reprises, %d nouveaux). "
        "Prioritaires=%d, réserve=%d",
        phase, len(tickers), len(phase_retries), len(remaining), len(primary), len(secondary),
    )

    batch_size = max(1, min(bp.CFG.batch_size, 50))
    attempted_total = valid_total = 0
    volume_quality_rejected = 0
    failed: list[str] = []
    processed_symbols: list[str] = []
    primary_processed_this_run = 0
    secondary_processed_this_run = 0
    errors: dict[str, int] = {}
    new_processed_total = 0
    next_cursor = cursor
    next_secondary_cursor = secondary_cursor

    try:
        metadata: dict[str, dict] = json.loads(metadata_path.read_text(encoding="utf-8"))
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
        volume_trash_updates: dict[str, tuple[str, str]] = {}
        for history_index, (symbol, history) in enumerate(history_items):
            if time.monotonic() >= bp.DEADLINE or bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                failed.extend(sym for sym, _ in history_items[history_index:])
                break

            if phase == "secondary":
                # Réserve : historique uniquement, sans fondamentaux ni actualités.
                # L'artefact la conserve à part ; le run 2 ne la scanne pas.
                valid_total += 1
                continue

            try:
                coverage = bp.history_volume_coverage(history, lookback=60)
                if coverage < bp.CFG.min_active_volume_ratio:
                    volume_quality_rejected += 1
                    volume_trash_updates[symbol] = ("regularite_volume_sous_seuil", "")
                    LOG.info(
                        "Historique prioritaire non transmis au scanner %s : volume présent sur %.1f%% des 60 dernières séances",
                        symbol, coverage * 100,
                    )
                    continue
                valid_total += 1
                indicators = bp.indicators(history)
                if not indicators:
                    continue
                score, _ = bp.technical_score(indicators)
                if score < bp.CFG.score_min:
                    continue

                fundamentals_failed = False
                try:
                    fundamentals = bp.get_fundamental_info(symbol)
                    cached_isin = bp.get_cached_isin(symbol)
                    if cached_isin:
                        fundamentals["isin"] = cached_isin
                        fundamentals["isin_source"] = bp.get_cached_isin_source(symbol)
                        # Profil public complémentaire uniquement si Yahoo n'a
                        # pas fourni les informations descriptives essentielles.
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
                except Exception as exc:
                    LOG.exception("Fondamentaux indisponibles pour %s", symbol)
                    fundamentals = {}
                    fundamentals_failed = True
                    if bp.is_yahoo_rate_limit_error(exc):
                        bp.open_yahoo_circuit(f"fondamentaux {symbol}: {type(exc).__name__}: {exc}")
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    failed.extend(sym for sym, _ in history_items[history_index:])
                    break
                company_name = str(fundamentals.get("longName") or fundamentals.get("shortName") or "")
                news = fetch_news(symbol, company_name)
                metadata[symbol] = {"fundamentals": fundamentals, "news": news}
                # L'absence d'actualités n'invalide pas une fiche ni son historique.
                if fundamentals_failed:
                    failed.append(symbol)
                if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
                    # Le titre courant est déjà exploitable; seul le reste du lot
                    # attend le prochain cycle après le coupe-circuit Yahoo.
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
            bp.save_scan_progress(
                state, next_cursor, list(dict.fromkeys(failed)),
                secondary_cursor=secondary_cursor,
                secondary_retry_tickers=secondary_retries,
            )
        else:
            next_secondary_cursor = min(len(secondary), secondary_cursor + new_processed_total)
            bp.save_scan_progress(
                state, len(primary), primary_retries,
                secondary_cursor=next_secondary_cursor,
                secondary_retry_tickers=list(dict.fromkeys(failed)),
            )

        LOG.info(
            "Phase %s : %d/%d titres parcourus | %d historiques reçus",
            phase, len(processed_symbols), len(tickers), valid_total,
        )
        if bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN:
            failed.extend(tickers[offset + len(batch):])
            LOG.error("Coupe-circuit Yahoo activé : arrêt propre, les titres restants seront repris")
            break
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset + len(batch):])
            LOG.warning("Deadline atteinte après sauvegarde du lot : arrêt propre")
            break

    # Si la file prioritaire est terminée avant la deadline, le même run
    # enchaîne immédiatement sur la réserve au lieu d'attendre le prochain cron.
    if (
        phase == "primary"
        and next_cursor >= len(primary)
        and not failed
        and secondary
        and time.monotonic() < bp.DEADLINE
        and not bp.yahoo_circuit_is_open()
    ):
        phase = "secondary"
        secondary_queue = list(dict.fromkeys(secondary_retries + secondary[secondary_cursor:]))
        secondary_retry_set = set(secondary_retries)
        secondary_new_processed = 0
        failed = []
        LOG.info(
            "Tous les titres prioritaires sont mémorisés : démarrage de la réserve (%d titres)",
            len(secondary_queue),
        )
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
            bp.save_scan_progress(
                state, len(primary), [],
                secondary_cursor=next_secondary_cursor,
                secondary_retry_tickers=list(dict.fromkeys(failed)),
            )
            LOG.info(
                "Réserve : %d/%d titres parcourus | %d historiques reçus",
                len(processed_symbols) - primary_processed_this_run,
                len(secondary_queue), len(histories),
            )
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
    # Le nombre de titres prioritaires déjà récupérés est cumulatif (pas limité au run courant).
    conn = bp.cache_connection()
    try:
        primary_cached = conn.execute(
            "SELECT COUNT(*) FROM histories h JOIN universe_membership u ON u.ticker=h.ticker "
            "WHERE u.tier='primary'"
        ).fetchone()[0]
        primary_histories_needing_refresh = conn.execute(
            "SELECT COUNT(*) FROM histories h JOIN universe_membership u ON u.ticker=h.ticker "
            "WHERE u.tier='primary' AND h.fetched_at < ?",
            (time.time() - bp.HISTORY_REFRESH_HOURS * 3600,),
        ).fetchone()[0]
    finally:
        conn.close()

    manifest = {
        "created_at": bp.now().isoformat(),
        "source_workflow": "Bourse Pepites Memoire",
        "collection_phase": phase,
        "tickers_requested": len(primary),
        "tickers_processed": int(primary_cached),
        "tickers_processed_this_run": primary_processed_this_run,
        "secondary_processed_this_run": secondary_processed_this_run,
        "universe_total": len(primary),
        "histories_available": primary_histories,
        "primary_histories_cached": int(primary_cached),
        "primary_histories_needing_refresh": int(primary_histories_needing_refresh),
        "history_archive_retention_days": None,
        "history_storage": "sqlite_permanent_incremental",
        "history_initial_period": "2y",
        "history_refresh_hours": bp.HISTORY_REFRESH_HOURS,
        "collection_complete": bool(primary_complete),
        "primary_collection_complete": bool(primary_complete),
        "secondary_tickers_requested": len(secondary),
        "secondary_tickers_processed": next_secondary_cursor,
        "secondary_histories_available": secondary_histories,
        "secondary_collection_complete": bool(
            next_secondary_cursor >= len(secondary) and not (failed if phase == "secondary" else secondary_retries)
        ),
        "pending_or_unavailable": max(0, len(primary) - int(primary_cached)),
        "metadata_available": metadata_count,
        "failed_or_pending": len(failed),
        "failed_primary": len(failed) if phase == "primary" else len(primary_retries),
        "failed_secondary": len(failed) if phase == "secondary" else len(secondary_retries),
        "history_cache_hits": bp.STATS.get("history_cache_hits", 0),
        "fundamental_cache_hits": bp.STATS.get("fundamental_cache_hits", 0),
        "news_cache_hits": bp.STATS.get("news_cache_hits", 0),
        "yahoo_calls_allowed": not bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN),
        "yahoo_circuit_open": bool(bp.YAHOO_CIRCUIT_OPEN or YAHOO_CIRCUIT_OPEN),
        "screener_diagnostics": state.get("screener_diagnostics", bp.SCREENER_DIAGNOSTICS),
        "screener_review_count": len(state.get("a_verifier", [])),
        "screener_review_symbols": state.get("a_verifier", []),
        "review_verification": state.get("verification_stats", {}),
        "verification_stats": state.get("verification_stats", {}),
        "secondary_rejection_reasons": state.get("raisons_secondaires", {}),
        "duplicate_isin_excluded": duplicate_isin_excluded,
        "history_volume_coverage_min": bp.CFG.min_active_volume_ratio,
        "history_volume_lookback_sessions": 60,
        "volume_quality_rejected_this_run": volume_quality_rejected,
        "cumulative_cache_export": True,
        "scanner_uses_secondary": False,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Dernier point de reprise, sans écraser l'état de la phase inactive.
    if phase == "primary":
        bp.save_scan_progress(
            state, next_cursor, failed,
            secondary_cursor=secondary_cursor,
            secondary_retry_tickers=secondary_retries,
        )
    elif phase == "secondary":
        bp.save_scan_progress(
            state, len(primary), primary_retries,
            secondary_cursor=next_secondary_cursor,
            secondary_retry_tickers=failed,
        )
    else:
        bp.save_scan_progress(
            state, len(primary), primary_retries,
            secondary_cursor=len(secondary),
            secondary_retry_tickers=secondary_retries,
        )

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

    LOG.info(
        "Artefact cumulatif : %d historiques prioritaires, %d historiques secondaires, "
        "%d fiches fondamentales/actualités ; phase=%s ; reprises=%d",
        primary_histories, secondary_histories, metadata_count, phase, len(failed),
    )
    # Un artefact partiel est valide dès qu'il contient des historiques prioritaires.
    return 0 if primary_histories > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())