#!/usr/bin/env python3
"""Run 1 : collecte Yahoo uniquement et produit l'artefact consommé offline au run 2."""
from __future__ import annotations

import argparse
import json
import logging
import re
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

import agents_bourse as bp

LOG = logging.getLogger("collect_market_data")


def safe_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", symbol)


def fetch_news(symbol: str) -> list[dict]:
    """Yahoo news is called only here, during the memory/collection workflow."""
    try:
        raw = yf.Ticker(symbol).news or []
    except Exception as exc:
        LOG.warning("Actualités indisponibles pour %s (%s)", symbol, type(exc).__name__)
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
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline_data"))
    parser.add_argument("--max-runtime", type=int, default=55)
    args = parser.parse_args()

    bp.STATS = {}
    bp.DRY_RUN = False
    bp.DEADLINE = time.monotonic() + args.max_runtime * 60 - bp.CFG.safety_seconds
    output = args.output_dir
    histories_dir = output / "histories"
    histories_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = output / "metadata.json"
    try:
        metadata: dict[str, dict] = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        metadata = {}

    tickers, cursor, state = bp.load_scan_universe()
    if not tickers:
        LOG.error("Le screener n'a fourni aucun ticker ; aucun second run ne sera déclenché")
        return 1

    # Un lot externe = un point de reprise. Le cache SQLite est commité par
    # download_histories ; l'état GitHub est également publié après chaque lot.
    batch_size = max(100, min(bp.CFG.batch_size * 20, 1000))
    attempted_total = valid_total = 0
    failed: list[str] = []
    processed_symbols: list[str] = []
    errors: dict[str, int] = {}
    next_cursor = cursor
    retry_symbols = set(str(x).upper() for x in state.get("a_reessayer", []))

    for offset in range(0, len(tickers), batch_size):
        if time.monotonic() >= bp.DEADLINE:
            failed.extend(tickers[offset:])
            break
        batch = tickers[offset:offset + batch_size]
        histories, missing, attempted = bp.download_histories(batch)
        processed_symbols.extend(batch)
        attempted_total += attempted
        failed.extend(missing)
        for symbol, history in histories.items():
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
                try:
                    fundamentals = bp._download_fundamental_info(symbol)
                except Exception as exc:
                    LOG.warning("Fondamentaux indisponibles %s (%s)", symbol, type(exc).__name__)
                    fundamentals = {}
                news = fetch_news(symbol)
                metadata[symbol] = {"fundamentals": fundamentals, "news": news}
            except Exception as exc:
                errors["serialize_or_enrich"] = errors.get("serialize_or_enrich", 0) + 1
                LOG.warning("Préparation des données impossible %s (%s)", symbol, type(exc).__name__)
        # Point de reprise durable après chaque lot : historiques déjà présents
        # dans SQLite/cache et métadonnées sérialisées avant de passer au suivant.
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
        new_processed = sum(1 for symbol in processed_symbols if symbol not in retry_symbols)
        next_cursor = min(len(state.get("candidats", [])), cursor + new_processed)
        # Les titres non encore traités restent dans candidats[cursor:] ;
        # a_reessayer ne doit contenir que les vrais échecs, sinon le curseur
        # ne progresserait jamais au prochain lancement.
        bp.save_scan_progress(state, next_cursor, list(dict.fromkeys(failed)))
        LOG.info("Collecte : %d/%d titres traités | %d historiques", len(processed_symbols), len(tickers), valid_total)

    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, default=str), encoding="utf-8")
    manifest = {
        "created_at": bp.now().isoformat(),
        "source_workflow": "Bourse Pepites Memoire",
        "tickers_requested": len(tickers),
        "tickers_processed": len(processed_symbols),
        "histories_available": valid_total,
        "metadata_available": len(metadata),
        "failed_or_pending": len(set(failed)),
        "yahoo_calls_allowed": True,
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
    LOG.info("Artefact prêt : %d historiques, %d fiches presse/fondamentaux, %d échecs/reprises",
             valid_total, len(metadata), len(set(failed)))
    # Un artefact partiel est utile pour la reprise mais ne doit pas déclencher
    # le scanner si aucun historique n'a été obtenu.
    return 0 if valid_total else 1


if __name__ == "__main__":
    raise SystemExit(main())
