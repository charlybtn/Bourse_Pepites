#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fusion des artefacts des shards : historiques, fiches, compteurs et manifest final contrôlé."""
from __future__ import annotations
import argparse, json, re, shutil, sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SUM_KEYS = ("tickers_requested", "tickers_processed", "tickers_processed_this_run", "failed_or_pending", "failed_primary", "failed_secondary", "history_cache_hits", "fundamental_cache_hits", "news_cache_hits", "yahoo_requests", "yahoo_pauses", "yahoo_wait_seconds", "review_retry_pending", "history_retry_pending", "volume_quality_rejected_this_run", "screener_review_count", "duplicate_isin_excluded", "pending_or_unavailable")


def safe_symbol(symbol):
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", str(symbol))


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _shard_id(directory):
    found = re.search(r"(\d+)$", directory.name)
    return int(found.group(1)) if found else -1


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _history_refresh_hours():
    """Lit HISTORY_REFRESH_HOURS depuis agents_bourse si possible ; sinon 3.0 (valeur historique)."""
    try:
        import agents_bourse as bp
        return float(bp.HISTORY_REFRESH_HOURS)
    except Exception:
        return 3.0


def merge(shards_root, out_dir, expected_shards=12):
    shards_root, out = Path(shards_root), Path(out_dir)
    (out / "histories").mkdir(parents=True, exist_ok=True)
    (out / "histories_secondary").mkdir(parents=True, exist_ok=True)
    merged_metadata, manifests, entries = {}, {}, {}
    total_secondary = 0
    same_ticker_removed = 0
    mismatches = []
    shard_dirs = sorted((d for d in shards_root.glob("bourse-pepites-shard-*") if d.is_dir()), key=_shard_id)
    for directory in shard_dirs:
        shard = _shard_id(directory)
        manifest = _read_json(directory / "manifest.json", None)
        if not isinstance(manifest, dict):
            mismatches.append({"shard": shard, "problem": "manifest_absent_ou_illisible"})
            continue
        manifests[shard] = manifest
        files = sorted((directory / "histories").glob("*.csv.gz"))
        declared = int(_number(manifest.get("histories_available")))
        if declared != len(files):
            mismatches.append({"shard": shard, "problem": "comptage_historiques", "declared": declared, "present": len(files)})
        metadata = _read_json(directory / "metadata.json", {})
        if not isinstance(metadata, dict):
            metadata = {}
        created = str(manifest.get("created_at") or "")
        by_safe = {}
        for symbol, meta in metadata.items():
            if not isinstance(meta, dict):
                continue
            previous = merged_metadata.get(symbol)
            if previous is None or str(previous.get("_manifest_created_at", "")) <= created:
                merged_metadata[symbol] = dict(meta, shard=shard, _manifest_created_at=created)
            info = meta.get("fundamentals") if isinstance(meta.get("fundamentals"), dict) else {}
            isin = str(info.get("isin") or "").strip().upper()
            try:
                price = float(info.get("currentPrice") or info.get("regularMarketPrice") or 0)
                volume = float(info.get("averageDailyVolume3Month") or info.get("averageVolume") or 0)
                cap = float(info.get("marketCap") or 0)
            except (TypeError, ValueError):
                price = volume = cap = 0.0
            by_safe[safe_symbol(symbol)] = (isin, (1 if info.get("isPrimaryListing") is True else 0, price * volume, cap))
        for csv_file in files:
            isin, rank = by_safe.get(csv_file.name[:-7], ("", (0, 0.0, 0.0)))
            key = csv_file.name
            previous = entries.get(key)
            if previous is not None:
                same_ticker_removed += 1
            if previous is None or previous["created"] <= created:
                entries[key] = {"file": csv_file, "isin": isin, "rank": rank, "shard": shard, "created": created}
        for csv_file in (directory / "histories_secondary").glob("*.csv.gz"):
            shutil.copy2(csv_file, out / "histories_secondary" / csv_file.name)
            total_secondary += 1
    seen_isin, no_isin = {}, []
    duplicate_isin_removed = 0
    for key, item in sorted(entries.items()):
        if not item["isin"]:
            no_isin.append(item)
            continue
        previous = seen_isin.get(item["isin"])
        if previous is None:
            seen_isin[item["isin"]] = item
        else:
            duplicate_isin_removed += 1
            if item["rank"] > previous["rank"]:
                seen_isin[item["isin"]] = item
    kept = no_isin + list(seen_isin.values())
    for item in kept:
        shutil.copy2(item["file"], out / "histories" / item["file"].name)
    for symbol in merged_metadata:
        merged_metadata[symbol].pop("_manifest_created_at", None)
    (out / "metadata.json").write_text(json.dumps(merged_metadata, ensure_ascii=False, default=str), encoding="utf-8")
    present_ids = sorted(manifests)
    expected_ids = list(range(expected_shards))
    missing = [i for i in expected_ids if i not in manifests]
    incomplete = [i for i in present_ids if manifests[i].get("primary_collection_complete") is not True]
    generations = sorted({str(m.get("universe_generation_id")) for m in manifests.values() if m.get("universe_generation_id")})
    totals = {key: sum(_number(m.get(key)) for m in manifests.values()) for key in SUM_KEYS}
    verification = {}
    for manifest in manifests.values():
        for key, value in (manifest.get("verification_stats") or {}).items():
            verification[key] = verification.get(key, 0) + _number(value)
    diagnostics = next((m.get("screener_diagnostics") for m in manifests.values() if m.get("screener_diagnostics")), {})
    all_complete = not missing and not incomplete
    first = next(iter(manifests.values()), {})
    final = {
        "created_at": datetime.now(ZoneInfo("Europe/Paris")).isoformat(),
        "source_workflow": "Bourse Pepites Memoire",
        "collection_phase": "merged",
        "shards_expected": expected_shards,
        "shards_received": len(manifests),
        "shards_merged": len(manifests),
        "shards_missing": missing,
        "shards_incomplete": incomplete,
        "tickers_requested": int(totals["tickers_requested"]),
        "tickers_processed": int(totals["tickers_processed"]),
        "histories_available": len(kept),
        "histories_declared_total": int(sum(_number(m.get("histories_available")) for m in manifests.values())),
        "histories_without_isin": len(no_isin),
        "secondary_histories_available": total_secondary,
        "metadata_available": len(merged_metadata),
        "duplicate_isin_removed": duplicate_isin_removed,
        "duplicate_same_ticker_removed": same_ticker_removed,
        "count_mismatches": mismatches,
        "collection_complete": all_complete,
        "primary_collection_complete": all_complete,
        "failed_or_pending": int(totals["failed_or_pending"]),
        "counters": {key: (round(value, 2) if isinstance(value, float) else int(value)) for key, value in totals.items()},
        "verification_stats": verification,
        "screener_diagnostics": diagnostics,
        "universe_generation_ids": generations,
        "universe_generation_consistent": len(generations) <= 1,
        "universe_complete": bool(first) and all(m.get("universe_complete") is True for m in manifests.values()),
        "per_shard": {str(i): {"histories": int(_number(m.get("histories_available"))), "complete": m.get("primary_collection_complete") is True, "failed_or_pending": int(_number(m.get("failed_or_pending"))), "verification_stats": m.get("verification_stats", {})} for i, m in sorted(manifests.items())},
        "history_archive_retention_days": None,
        "history_storage": "sqlite_permanent_incremental",
        "history_initial_period": "2y",
        "history_refresh_hours": _history_refresh_hours(),
        "cumulative_cache_export": True,
        "scanner_uses_secondary": False,
    }
    (out / "manifest.json").write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
    return final


def verify(out_dir):
    root = Path(out_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    present = [p for p in (root / "histories").glob("*.csv.gz") if p.is_file() and p.stat().st_size > 0]
    if len(present) != int(manifest.get("histories_available", -1)):
        raise SystemExit(f"Comptage incohérent : {len(present)} fichiers pour {manifest.get('histories_available')} déclarés")
    if manifest.get("count_mismatches"):
        print(f"ATTENTION : écarts de comptage entre manifests et fichiers : {manifest['count_mismatches']}")
    return manifest


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("merge")
    m.add_argument("--shards-root", default="shards")
    m.add_argument("--out", default="pipeline_data")
    m.add_argument("--expected", type=int, default=12)
    v = sub.add_parser("verify")
    v.add_argument("--dir", default="pipeline_data")
    args = parser.parse_args()
    if args.command == "merge":
        final = merge(args.shards_root, args.out, args.expected)
        print(f"Fusion : {final['shards_received']}/{final['shards_expected']} shards (manquants {final['shards_missing']}, incomplets {final['shards_incomplete']}), {final['histories_available']} historiques dont {final['histories_without_isin']} sans ISIN, {final['metadata_available']} fiches, {final['duplicate_isin_removed']} doublons ISIN")
        if final["shards_received"] == 0:
            return 1
        # Si tous les shards attendus sont présents MAIS avec des écarts de comptage
        # entre manifests et fichiers, l'artefact est incohérent : on échoue au merge
        # plutôt que de le publier et de laisser le run 2 échouer (symptôme décalé).
        if final["shards_received"] == args.expected and final.get("count_mismatches"):
            print(f"ATTENTION : {len(final['count_mismatches'])} écart(s) de comptage détecté(s) malgré {final['shards_received']}/{args.expected} shards reçus. Arrêt pour éviter de publier un artefact incohérent.")
            return 2
        return 0
    manifest = verify(args.dir)
    print(f"Artefact fusionné : {manifest['histories_available']} historiques, {manifest.get('metadata_available')} fiches, {manifest.get('duplicate_isin_removed', 0)} doublons ISIN")
    return 0


if __name__ == "__main__":
    sys.exit(main())