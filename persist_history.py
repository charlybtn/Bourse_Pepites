#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Snapshot compressé et segmenté de SQLite sur une branche Git dédiée."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "cache_bourse.sqlite3"
BRANCH = "history-store"
PART_BYTES = 90 * 1024 * 1024  # sous la limite GitHub de 100 Mo par fichier
MAX_ARCHIVE_BYTES = 500 * 1024 * 1024  # garde-fou de taille du dépôt


def run(args: list[str], *, input_text: str | None = None, check: bool = True):
    return subprocess.run(
        args, cwd=ROOT, input=input_text, text=True, capture_output=True, check=check
    )


def _check_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise RuntimeError(f"Base SQLite invalide : {result}")


def _database_freshness(path: Path) -> tuple[float, int]:
    """Compare cache et snapshot pour ne pas écraser un cache local plus récent."""
    if not path.exists():
        return (0.0, 0)
    conn = sqlite3.connect(path)
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        latest = 0.0
        total_rows = 0
        for table, stamp_column in (
            ("histories", "fetched_at"),
            ("fundamentals", "fetched_at"),
            ("news", "fetched_at"),
            ("trash_memory", "rejected_at"),
            ("isin_registry", "verified_at"),
            ("universe_membership", "updated_at"),
        ):
            if table not in tables:
                continue
            row = conn.execute(
                f"SELECT COALESCE(MAX({stamp_column}),0), COUNT(*) FROM {table}"
            ).fetchone()
            latest = max(latest, float(row[0] or 0))
            total_rows += int(row[1] or 0)
        return latest, total_rows
    except sqlite3.Error:
        return (0.0, 0)
    finally:
        conn.close()


def restore() -> int:
    fetched = run(
        ["git", "fetch", "origin", f"refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}"],
        check=False,
    )
    if fetched.returncode:
        print("Aucune branche history-store disponible : premier cycle sans snapshot restauré.")
        return 0
    ref = f"refs/remotes/origin/{BRANCH}"
    listed = run(["git", "ls-tree", "-r", "--name-only", ref], check=False)
    if listed.returncode:
        print("Impossible de lire la branche history-store; conservation du cache local.")
        return 0
    parts = sorted(
        line.strip() for line in listed.stdout.splitlines()
        if line.strip().startswith("cache_bourse.sqlite3.gz.part")
    )
    if not parts:
        print("Aucun fragment SQLite dans history-store; conservation du cache local.")
        return 0
    with tempfile.TemporaryDirectory(prefix="history-restore-") as work:
        workdir = Path(work)
        archive = workdir / "cache.sqlite3.gz"
        with archive.open("wb") as target:
            for name in parts:
                result = subprocess.run(
                    ["git", "show", f"{ref}:{name}"], cwd=ROOT,
                    capture_output=True, check=False,
                )
                if result.returncode:
                    raise RuntimeError(f"Fragment manquant ou illisible : {name}")
                target.write(result.stdout)
        restored = workdir / "cache_bourse.sqlite3"
        with gzip.open(archive, "rb") as source, restored.open("wb") as target:
            shutil.copyfileobj(source, target, length=4 * 1024 * 1024)
        _check_database(restored)
        local_freshness = _database_freshness(DB)
        remote_freshness = _database_freshness(restored)
        if DB.exists() and local_freshness > remote_freshness:
            print(
                "Cache local plus récent que history-store : restauration distante ignorée "
                f"(local={local_freshness}, distant={remote_freshness})."
            )
            return 0
        for suffix in ("-wal", "-shm"):
            (ROOT / f"cache_bourse.sqlite3{suffix}").unlink(missing_ok=True)
        shutil.copy2(restored, DB)
        # Vérification post-restauration : un fragment disque peut être
        # corrompu au niveau du système de fichiers du runner sans que le
        # contrôle gzip l'ait détecté (cas rare mais déjà observé en CI).
        try:
            conn = sqlite3.connect(DB)
            try:
                check = conn.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                conn.close()
            if check != "ok":
                print(
                    f"ATTENTION : intégrité post-restauration compromise ({check}). "
                    "Suppression pour redémarrer à vide au prochain cycle.",
                    file=sys.stderr,
                )
                for suffix in ("", "-wal", "-shm"):
                    (ROOT / f"cache_bourse.sqlite3{suffix}").unlink(missing_ok=True)
                return 1
        except sqlite3.Error as exc:
            print(f"Vérification post-restauration impossible : {exc}", file=sys.stderr)
    print(f"Base historique restaurée depuis {len(parts)} fragment(s) ({DB.stat().st_size} octets).")
    return 0


def save() -> int:
    if not DB.exists():
        print("Base SQLite absente : aucune sauvegarde à publier.")
        return 0
    conn = sqlite3.connect(DB)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise RuntimeError(f"Base SQLite invalide, sauvegarde refusée : {result}")

    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"])

    with tempfile.TemporaryDirectory(prefix="history-save-") as work:
        workdir = Path(work)
        archive = workdir / "cache.sqlite3.gz"
        with DB.open("rb") as source, gzip.open(archive, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target, length=4 * 1024 * 1024)
        compressed_size = archive.stat().st_size
        if compressed_size > MAX_ARCHIVE_BYTES:
            raise RuntimeError(
                f"Snapshot compressé trop volumineux ({compressed_size} octets; "
                f"maximum {MAX_ARCHIVE_BYTES}). Un stockage objet externe sera nécessaire."
            )

        entries = []
        part_count = 0
        with archive.open("rb") as source:
            while True:
                chunk = source.read(PART_BYTES)
                if not chunk:
                    break
                part = workdir / f"cache_bourse.sqlite3.gz.part{part_count:03d}"
                part.write_bytes(chunk)
                blob = run(["git", "hash-object", "-w", str(part)]).stdout.strip()
                entries.append(f"100644 blob {blob}\t{part.name}")
                part_count += 1
        metadata = workdir / "snapshot.json"
        metadata.write_text(json.dumps({
            "format": 1,
            "compression": "gzip",
            "database_bytes": DB.stat().st_size,
            "compressed_bytes": compressed_size,
            "parts": part_count,
        }, indent=2), encoding="utf-8")
        meta_blob = run(["git", "hash-object", "-w", str(metadata)]).stdout.strip()
        entries.append(f"100644 blob {meta_blob}\tsnapshot.json")
        tree = run(["git", "mktree"], input_text="\n".join(sorted(entries)) + "\n").stdout.strip()
        commit = run(["git", "commit-tree", tree, "-m", "Snapshot SQLite historique"]).stdout.strip()
        pushed = run(["git", "push", "--force", "origin", f"{commit}:refs/heads/{BRANCH}"], check=False)
        if pushed.returncode:
            raise RuntimeError("Publication de history-store refusée : " + pushed.stderr[-1200:])
    print(
        f"Base SQLite sauvegardée dans origin/{BRANCH} : "
        f"{DB.stat().st_size} octets, {compressed_size} octets compressés, {part_count} fragment(s)."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("restore", "save"))
    args = parser.parse_args()
    return restore() if args.action == "restore" else save()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERREUR persistance historique : {exc}", file=sys.stderr)
        raise SystemExit(1)