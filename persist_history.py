#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Snapshot compressé et segmenté de SQLite sur une branche Git dédiée.

Règles de sécurité :
- une branche distante absente (premier cycle) n'est pas une erreur ; une erreur Git ou réseau est fatale ;
- la sélection entre base locale et distante suit : intégrité, puis complétude, puis fraîcheur ;
- une restauration échouée empêche toute sauvegarde ultérieure (marqueur) ;
- la référence distante n'est déplacée qu'après validation complète du snapshot (le précédent reste intact sinon).
"""
from __future__ import annotations
import argparse, gzip, hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "cache_bourse.sqlite3"
SHARD = os.getenv("SHARD", "")
BRANCH = f"history-store-{SHARD}" if SHARD else "history-store"
PART_BYTES = 90 * 1024 * 1024
MAX_ARCHIVE_BYTES = 500 * 1024 * 1024
MIN_SNAPSHOT_RATIO = 0.5
COMPLETENESS_MARGIN = 1.02
ESSENTIAL_TABLES = (
    ("histories", "fetched_at"),
    ("fundamentals", "fetched_at"),
    ("news", "fetched_at"),
    ("trash_memory", "rejected_at"),
    ("isin_registry", "verified_at"),
    ("universe_membership", "updated_at"),
)
MERGE_TABLES = ESSENTIAL_TABLES + (("isin_lookup_cache", "expires_at"), ("discovery_state", "updated_at"))


class PersistError(RuntimeError):
    pass


def run(args, *, input_text=None, check=True):
    return subprocess.run(args, cwd=ROOT, input=input_text, text=True, capture_output=True, check=check)


def _marker():
    return ROOT / f".history_restore_failed_{BRANCH}"


def _check_database(path):
    conn = sqlite3.connect(path)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise PersistError(f"Base SQLite invalide : {result}")


def _database_profile(path):
    """Lignes et date maximale des tables essentielles."""
    profile = {"rows": 0, "latest": 0.0, "tables": {}}
    if not Path(path).exists():
        return profile
    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table, stamp in ESSENTIAL_TABLES:
            if table not in tables:
                continue
            row = conn.execute(f"SELECT COALESCE(MAX({stamp}),0), COUNT(*) FROM {table}").fetchone()
            profile["tables"][table] = (int(row[1] or 0), float(row[0] or 0))
            profile["rows"] += int(row[1] or 0)
            profile["latest"] = max(profile["latest"], float(row[0] or 0))
    except sqlite3.Error:
        return {"rows": 0, "latest": 0.0, "tables": {}}
    finally:
        conn.close()
    return profile


def _database_freshness(path):
    profile = _database_profile(path)
    return profile["latest"], profile["rows"]


def _prefer_remote(local, remote):
    """Intégrité déjà vérifiée ; complétude d'abord, fraîcheur ensuite."""
    if local["rows"] == 0:
        return remote["rows"] > 0 or remote["latest"] >= local["latest"]
    if remote["rows"] == 0:
        return False
    if remote["rows"] >= local["rows"] * COMPLETENESS_MARGIN:
        return True
    if local["rows"] >= remote["rows"] * COMPLETENESS_MARGIN:
        return False
    return remote["latest"] > local["latest"]


def _merge_missing_rows(base_path, other_path):
    """Fusion transactionnelle : ajoute les lignes absentes de base et ne remplace que par une ligne plus récente."""
    conn = sqlite3.connect(base_path)
    merged = {}
    try:
        conn.execute("ATTACH DATABASE ? AS other", (str(other_path),))
        base_tables = {row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall()}
        other_tables = {row[0] for row in conn.execute("SELECT name FROM other.sqlite_master WHERE type='table'").fetchall()}
        conn.execute("BEGIN")
        for table, stamp in MERGE_TABLES:
            if table not in base_tables or table not in other_tables:
                continue
            base_info = conn.execute(f"PRAGMA main.table_info({table})").fetchall()
            base_cols = [row[1] for row in base_info]
            other_cols = [row[1] for row in conn.execute(f"PRAGMA other.table_info({table})").fetchall()]
            pk_cols = [row[1] for row in sorted(base_info, key=lambda r: r[5]) if row[5] > 0]
            if base_cols != other_cols or not pk_cols or stamp not in base_cols:
                continue
            cols = ", ".join(base_cols)
            updates = ", ".join(f"{c}=excluded.{c}" for c in base_cols if c not in pk_cols)
            before = conn.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
            if updates:
                sql = f"INSERT INTO main.{table}({cols}) SELECT {cols} FROM other.{table} WHERE true ON CONFLICT({', '.join(pk_cols)}) DO UPDATE SET {updates} WHERE excluded.{stamp} > main.{table}.{stamp}"
            else:
                sql = f"INSERT OR IGNORE INTO main.{table}({cols}) SELECT {cols} FROM other.{table}"
            conn.execute(sql)
            merged[table] = conn.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0] - before
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.close()
    return merged


def _remote_branch_state():
    """'present' ou 'absent' ; lève PersistError si origin est injoignable ou refuse l'accès."""
    result = run(["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{BRANCH}"], check=False)
    if result.returncode == 0:
        return "present"
    if result.returncode == 2:
        return "absent"
    raise PersistError(f"Interrogation de origin impossible (code {result.returncode}) : {(result.stderr or '')[-400:]}")


def _fetch_branch():
    fetched = run(["git", "fetch", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}"], check=False)
    if fetched.returncode:
        raise PersistError(f"Branche {BRANCH} présente mais fetch impossible : {(fetched.stderr or '')[-400:]}")
    return f"refs/remotes/origin/{BRANCH}"


def _read_remote_meta(ref):
    shown = run(["git", "show", f"{ref}:snapshot.json"], check=False)
    if shown.returncode:
        return None
    try:
        meta = json.loads(shown.stdout)
    except ValueError:
        return None
    return meta if isinstance(meta, dict) else None


def _remote_snapshot_bytes():
    if _remote_branch_state() == "absent":
        return 0
    meta = _read_remote_meta(_fetch_branch())
    try:
        return int((meta or {}).get("database_bytes", 0))
    except (TypeError, ValueError):
        return 0


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore():
    marker = _marker()
    marker.unlink(missing_ok=True)
    try:
        return _restore()
    except Exception as exc:
        marker.write_text(f"restauration non vérifiée : {exc}\n", encoding="utf-8")
        raise


def _restore():
    if _remote_branch_state() == "absent":
        print(f"Branche {BRANCH} absente : premier cycle sans snapshot restauré.")
        return 0
    ref = _fetch_branch()
    listed = run(["git", "ls-tree", "-r", "--name-only", ref], check=False)
    if listed.returncode:
        raise PersistError(f"Contenu de {BRANCH} illisible : {(listed.stderr or '')[-400:]}")
    parts = sorted(line.strip() for line in listed.stdout.splitlines() if line.strip().startswith("cache_bourse.sqlite3.gz.part"))
    if not parts:
        print(f"Branche {BRANCH} sans fragment SQLite : aucune restauration.")
        return 0
    meta = _read_remote_meta(ref)
    if meta is None:
        raise PersistError(f"snapshot.json absent ou illisible dans {BRANCH}")
    if int(meta.get("parts", -1)) != len(parts):
        raise PersistError(f"Nombre de fragments incohérent : {len(parts)} trouvés, {meta.get('parts')} annoncés")
    with tempfile.TemporaryDirectory(prefix="history-restore-") as work:
        workdir = Path(work)
        archive = workdir / "cache.sqlite3.gz"
        with archive.open("wb") as target:
            for name in parts:
                result = subprocess.run(["git", "show", f"{ref}:{name}"], cwd=ROOT, capture_output=True, check=False)
                if result.returncode:
                    raise PersistError(f"Fragment manquant ou illisible : {name}")
                target.write(result.stdout)
        if meta.get("compressed_bytes") is not None and archive.stat().st_size != int(meta["compressed_bytes"]):
            raise PersistError("Taille de l'archive différente de snapshot.json")
        if meta.get("sha256_archive") and _sha256(archive) != meta["sha256_archive"]:
            raise PersistError("Somme de contrôle de l'archive invalide")
        restored = workdir / "cache_bourse.sqlite3"
        try:
            with gzip.open(archive, "rb") as source, restored.open("wb") as target:
                shutil.copyfileobj(source, target, length=4 * 1024 * 1024)
        except (OSError, EOFError) as exc:
            raise PersistError(f"Archive gzip corrompue : {exc}") from exc
        if meta.get("database_bytes") is not None and restored.stat().st_size != int(meta["database_bytes"]):
            raise PersistError("Taille de la base restaurée différente de snapshot.json")
        _check_database(restored)
        local_valid = DB.exists()
        if local_valid:
            try:
                _check_database(DB)
            except (PersistError, sqlite3.Error):
                local_valid = False
                print(f"Base locale invalide : remplacement par {BRANCH}.", file=sys.stderr)
        local_profile = _database_profile(DB) if local_valid else {"rows": 0, "latest": 0.0, "tables": {}}
        remote_profile = _database_profile(restored)
        candidate = workdir / "candidate.sqlite3"
        if local_valid:
            backup = Path(tempfile.gettempdir()) / f"cache_bourse_{BRANCH}.pre-restore.sqlite3"
            shutil.copy2(DB, backup)
            if _prefer_remote(local_profile, remote_profile):
                shutil.copy2(restored, candidate)
                other, choice = DB, "distante"
            else:
                shutil.copy2(DB, candidate)
                other, choice = restored, "locale"
            try:
                merged = _merge_missing_rows(candidate, other)
                _check_database(candidate)
                print(f"Base {choice} retenue (locale={local_profile['rows']} lignes, distante={remote_profile['rows']} lignes) ; lignes ajoutées par fusion : {merged}")
            except (sqlite3.Error, PersistError) as exc:
                print(f"Fusion ignorée ({type(exc).__name__}: {exc}) ; base {choice} conservée telle quelle.", file=sys.stderr)
                shutil.copy2(restored if choice == "distante" else DB, candidate)
        else:
            shutil.copy2(restored, candidate)
            print(f"Base distante {BRANCH} restaurée ({remote_profile['rows']} lignes).")
        _check_database(candidate)
        for suffix in ("-wal", "-shm"):
            (ROOT / f"cache_bourse.sqlite3{suffix}").unlink(missing_ok=True)
        staged = DB.with_suffix(".sqlite3.new")
        shutil.copy2(candidate, staged)
        os.replace(staged, DB)
    _check_database(DB)
    print(f"Base historique prête depuis {len(parts)} fragment(s) ({DB.stat().st_size} octets).")
    return 0


def save():
    if _marker().exists():
        raise PersistError("Sauvegarde refusée : la restauration de cette branche n'a pas été vérifiée.")
    if not DB.exists():
        print("Base SQLite absente : aucune sauvegarde à publier.")
        return 0
    conn = sqlite3.connect(DB)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    _check_database(DB)
    local_profile = _database_profile(DB)
    state = _remote_branch_state()
    remote_meta = None
    if state == "present":
        remote_meta = _read_remote_meta(_fetch_branch())
    force = os.getenv("FORCE_SNAPSHOT_SAVE") == "1"
    if remote_meta and not force:
        remote_bytes = int(remote_meta.get("database_bytes", 0) or 0)
        remote_rows = int(remote_meta.get("rows", 0) or 0)
        if remote_bytes and DB.stat().st_size < remote_bytes * MIN_SNAPSHOT_RATIO:
            raise PersistError(f"Sauvegarde refusée : base locale ({DB.stat().st_size} octets) inférieure à {int(MIN_SNAPSHOT_RATIO * 100)} % du snapshot distant ({remote_bytes} octets). FORCE_SNAPSHOT_SAVE=1 pour forcer.")
        if remote_rows and local_profile["rows"] < remote_rows * MIN_SNAPSHOT_RATIO:
            raise PersistError(f"Sauvegarde refusée : {local_profile['rows']} lignes locales contre {remote_rows} dans le snapshot distant. FORCE_SNAPSHOT_SAVE=1 pour forcer.")
    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"])
    with tempfile.TemporaryDirectory(prefix="history-save-") as work:
        workdir = Path(work)
        archive = workdir / "cache.sqlite3.gz"
        database_sha = _sha256(DB)
        with DB.open("rb") as source, gzip.open(archive, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target, length=4 * 1024 * 1024)
        compressed_size = archive.stat().st_size
        if compressed_size > MAX_ARCHIVE_BYTES:
            raise PersistError(f"Snapshot compressé trop volumineux ({compressed_size} octets; maximum {MAX_ARCHIVE_BYTES}). Un stockage objet externe sera nécessaire.")
        digest = hashlib.sha256()
        try:
            with gzip.open(archive, "rb") as check:
                for chunk in iter(lambda: check.read(4 * 1024 * 1024), b""):
                    digest.update(chunk)
        except (OSError, EOFError) as exc:
            raise PersistError(f"Archive gzip invalide après compression : {exc}") from exc
        if digest.hexdigest() != database_sha:
            raise PersistError("Archive gzip différente de la base source : sauvegarde refusée")
        archive_sha = _sha256(archive)
        entries = []
        part_paths = []
        with archive.open("rb") as source:
            while True:
                chunk = source.read(PART_BYTES)
                if not chunk:
                    break
                part = workdir / f"cache_bourse.sqlite3.gz.part{len(part_paths):03d}"
                part.write_bytes(chunk)
                part_paths.append(part)
        reassembled = hashlib.sha256()
        for part in part_paths:
            reassembled.update(part.read_bytes())
        if reassembled.hexdigest() != archive_sha or sum(p.stat().st_size for p in part_paths) != compressed_size:
            raise PersistError("Fragments incohérents avec l'archive : sauvegarde refusée")
        for part in part_paths:
            blob = run(["git", "hash-object", "-w", str(part)]).stdout.strip()
            entries.append(f"100644 blob {blob}\t{part.name}")
        metadata = workdir / "snapshot.json"
        metadata.write_text(json.dumps({"format": 2, "compression": "gzip", "database_bytes": DB.stat().st_size, "compressed_bytes": compressed_size, "parts": len(part_paths), "sha256_database": database_sha, "sha256_archive": archive_sha, "rows": local_profile["rows"], "latest": local_profile["latest"]}, indent=2), encoding="utf-8")
        meta_blob = run(["git", "hash-object", "-w", str(metadata)]).stdout.strip()
        entries.append(f"100644 blob {meta_blob}\tsnapshot.json")
        tree = run(["git", "mktree"], input_text="\n".join(sorted(entries)) + "\n").stdout.strip()
        commit = run(["git", "commit-tree", tree, "-m", "Snapshot SQLite historique"]).stdout.strip()
        pushed = run(["git", "push", "--force", "origin", f"{commit}:refs/heads/{BRANCH}"], check=False)
        if pushed.returncode:
            raise PersistError(f"Publication de {BRANCH} refusée (snapshot précédent conservé) : " + (pushed.stderr or "")[-1200:])
        confirmed = run(["git", "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}"], check=False)
        if confirmed.returncode or commit not in confirmed.stdout:
            raise PersistError(f"Publication de {BRANCH} non confirmée par origin")
    print(f"Base SQLite sauvegardée dans origin/{BRANCH} : {DB.stat().st_size} octets, {compressed_size} octets compressés, {len(part_paths)} fragment(s), {local_profile['rows']} lignes.")
    return 0


def main():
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
