"""Safe SQLite backup, verification, retention and restore.

Standard library only. Snapshots go through the sqlite3 online backup API, so a
copy is consistent even while the application keeps writing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "BackupError",
    "BackupResult",
    "TOOL_VERSION",
    "backup",
    "verify",
    "prune",
    "restore",
    "list_backups",
    "drill",
    "manifest_path",
]

TOOL_VERSION = "0.1.0"
SUFFIX = ".sqlite3"
MANIFEST_SUFFIX = ".manifest.json"
SIDECARS = ("-wal", "-shm", "-journal")


class BackupError(RuntimeError):
    """Raised when an operation cannot be completed safely."""


@dataclass
class BackupResult:
    path: Path
    manifest: dict
    pruned: list = field(default_factory=list)


def manifest_path(backup_path) -> Path:
    backup_path = Path(backup_path)
    return backup_path.with_name(backup_path.name + MANIFEST_SUFFIX)


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_readonly(path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _facts(path) -> dict:
    """Facts about a database file, read without modifying it."""
    conn = _connect_readonly(path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        integrity = row[0] if row else "unknown"
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "integrity_check": integrity,
        "page_size": page_size,
        "page_count": page_count,
        "schema_version": schema_version,
        "user_version": user_version,
        "tables": tables,
    }


def table_counts(path) -> dict:
    """Row count per user table, used by the restore drill."""
    conn = _connect_readonly(path)
    try:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {name: conn.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in names}
    finally:
        conn.close()


def _write_manifest(target: Path) -> dict:
    manifest = {
        "tool": "sqlite-backup",
        "tool_version": TOOL_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file": target.name,
        "size_bytes": target.stat().st_size,
        "sha256": sha256_file(target),
    }
    manifest.update(_facts(target))
    manifest_path(target).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def backup(source, dest_dir, *, prefix="backup", keep=None, timestamp=None) -> BackupResult:
    """Take a consistent snapshot of *source* into *dest_dir*.

    keep: when set, only the newest N backups with this prefix are retained.
    """
    source = Path(source)
    if not source.is_file():
        raise BackupError(f"database not found: {source}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
        raise BackupError("prefix must contain only letters, digits, underscores or hyphens")
    if keep is not None and keep < 1:
        raise BackupError("keep must be 1 or more")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = timestamp or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    target = dest_dir / f"{prefix}-{stamp}{SUFFIX}"
    if target.exists():
        raise BackupError(f"backup target already exists: {target}")

    source_conn = _connect_readonly(source)
    try:
        target_conn = sqlite3.connect(str(target))
        try:
            # One step: a single consistent snapshot, writers may continue.
            source_conn.backup(target_conn)
            # A backup must be one self-contained file, so drop WAL mode.
            target_conn.execute("PRAGMA journal_mode=DELETE")
            target_conn.commit()
        finally:
            target_conn.close()
    finally:
        source_conn.close()

    manifest = _write_manifest(target)
    pruned = prune(dest_dir, keep, prefix=prefix) if keep is not None else []
    return BackupResult(target, manifest, pruned)


def verify(backup_path, *, check_manifest=True) -> dict:
    """Check a backup against its manifest hash and SQLite integrity check."""
    path = Path(backup_path)
    if not path.is_file():
        raise BackupError(f"backup not found: {path}")
    report = {
        "path": str(path),
        "ok": False,
        "reason": "",
        "size_bytes": path.stat().st_size,
    }
    if check_manifest:
        sidecar = manifest_path(path)
        if not sidecar.is_file():
            report["reason"] = f"manifest missing: {sidecar.name}"
            return report
        try:
            manifest = json.loads(sidecar.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("manifest must be an object")
        except (ValueError, OSError) as exc:
            report["reason"] = f"invalid manifest: {exc}"
            return report
        report["sha256"] = sha256_file(path)
        if report["sha256"] != manifest.get("sha256"):
            report["reason"] = "sha256 mismatch: file changed since the backup was written"
            return report
        report["manifest"] = manifest
    try:
        facts = _facts(path)
    except sqlite3.DatabaseError as exc:
        report["reason"] = f"not a readable SQLite database: {exc}"
        return report
    report["facts"] = facts
    if facts["integrity_check"] != "ok":
        report["reason"] = f"integrity_check: {facts['integrity_check']}"
        return report
    report["ok"] = True
    report["reason"] = "ok"
    return report


def list_backups(directory, prefix=None) -> list:
    directory = Path(directory)
    if not directory.is_dir():
        raise BackupError(f"directory not found: {directory}")
    files = [p for p in directory.glob(f"*{SUFFIX}") if p.is_file() and not p.is_symlink() and manifest_path(p).is_file() and verify(p)["ok"]]
    if prefix:
        files = [p for p in files if p.name.startswith(f"{prefix}-")]
    return sorted(files, key=lambda p: p.name)


def prune(directory, keep, *, prefix=None) -> list:
    """Delete all but the newest *keep* backups. Never touches the newest one."""
    if keep < 1:
        raise BackupError("keep must be 1 or more: the newest backup is never deleted")
    files = list_backups(directory, prefix)
    removed = []
    for path in files[:-keep]:
        path.unlink()
        sidecar = manifest_path(path)
        if sidecar.exists():
            sidecar.unlink()
        removed.append(path)
    return removed


def restore(backup_path, target_path, *, safety_copy=True, timestamp=None, app_stopped=False) -> dict:
    """Replace *target_path* with *backup_path*, verifying before and after."""
    backup_path = Path(backup_path)
    target_path = Path(target_path)
    if not app_stopped:
        raise BackupError("stop all application connections and pass app_stopped=True / --app-stopped")
    if backup_path.resolve() == target_path.resolve():
        raise BackupError("restore target must differ from backup")
    if target_path.is_symlink():
        raise BackupError("refusing symlink target")
    if any(target_path.with_name(target_path.name + x).exists() for x in SIDECARS):
        raise BackupError("target has WAL/SHM/journal files; stop the app and close SQLite cleanly first")
    report = verify(backup_path)
    if not report["ok"]:
        raise BackupError(f"refusing to restore {backup_path.name}: {report['reason']}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging = target_path.with_name(target_path.name + ".restoring")
    if staging.exists():
        raise BackupError("staging file already exists; inspect it first")
    shutil.copyfile(backup_path, staging)
    staged = verify(staging, check_manifest=False)
    if not staged["ok"]:
        staging.unlink(missing_ok=True)
        raise BackupError(f"staged copy failed verification: {staged['reason']}")

    safety = None
    if target_path.exists() and safety_copy:
        stamp = timestamp or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        safety = target_path.with_name(f"{target_path.name}.pre-restore-{stamp}")
        if safety.exists():
            raise BackupError("safety copy already exists")
        shutil.copyfile(target_path, safety)

    os.replace(staging, target_path)

    final = verify(target_path, check_manifest=False)
    if not final["ok"]:
        raise BackupError(f"restored database failed verification: {final['reason']}")
    return {
        "target": str(target_path),
        "safety_copy": str(safety) if safety else None,
        "facts": final["facts"],
    }


def drill(source, workdir=None) -> dict:
    """Backup, verify, restore and compare row counts. A restore nobody tested is a guess."""
    source = Path(source)
    if not source.is_file():
        raise BackupError(f"database not found: {source}")
    work = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="sqlite-backup-drill-"))
    work.mkdir(parents=True, exist_ok=True)
    result = backup(source, work, prefix="drill")
    check = verify(result.path)
    restored = work / "restored.sqlite3"
    restore(result.path, restored, safety_copy=False, app_stopped=True)
    before = table_counts(result.path)
    after = table_counts(restored)
    return {
        "backup": str(result.path),
        "verify_ok": check["ok"],
        "tables_match": before == after,
        "before": before,
        "after": after,
        "workdir": str(work),
    }


"""Command line interface for sqlite-backup."""



import argparse
import json
import sys




def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sqlite-backup",
        description="Back up, verify, prune and restore SQLite databases safely.",
    )
    parser.add_argument("--version", action="version", version=f"sqlite-backup {TOOL_VERSION}")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    take = sub.add_parser("backup", help="create a consistent online backup")
    take.add_argument("database")
    take.add_argument("--to", dest="dest", required=True, help="directory that holds the backups")
    take.add_argument("--prefix", default="backup", help="file name prefix (default: backup)")
    take.add_argument("--keep", type=int, default=None, help="keep only the newest N backups")

    check = sub.add_parser("verify", help="verify a backup against its manifest")
    check.add_argument("backup")

    drop = sub.add_parser("prune", help="keep only the newest N backups")
    drop.add_argument("directory")
    drop.add_argument("--keep", type=int, required=True)
    drop.add_argument("--prefix", default=None)

    put = sub.add_parser("restore", help="restore a backup atomically")
    put.add_argument("backup")
    put.add_argument("--to", dest="target", required=True)
    put.add_argument("--no-safety-copy", action="store_true")
    put.add_argument("--app-stopped", action="store_true", help="confirm all target database connections are closed")

    show = sub.add_parser("list", help="list backups in a directory")
    show.add_argument("directory")
    show.add_argument("--prefix", default=None)

    run = sub.add_parser("drill", help="backup, verify, restore and compare row counts")
    run.add_argument("database")
    run.add_argument("--workdir", default=None)
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "backup":
            result = backup(args.database, args.dest, prefix=args.prefix, keep=args.keep)
            payload = {
                "backup": str(result.path),
                "size_bytes": result.manifest["size_bytes"],
                "sha256": result.manifest["sha256"],
                "integrity_check": result.manifest["integrity_check"],
                "pruned": [str(p) for p in result.pruned],
            }
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"backup  {result.path}")
                print(f"size    {_human_size(payload['size_bytes'])}")
                print(f"sha256  {payload['sha256']}")
                print(f"check   {payload['integrity_check']}")
                for path in result.pruned:
                    print(f"pruned  {path}")
            return 0

        if args.command == "verify":
            report = verify(args.backup)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(f"{'OK' if report['ok'] else 'FAILED'}  {report['path']}")
                print(f"reason  {report['reason']}")
            return 0 if report["ok"] else 2

        if args.command == "prune":
            removed = prune(args.directory, args.keep, prefix=args.prefix)
            if args.json:
                print(json.dumps({"removed": [str(p) for p in removed]}, indent=2))
            else:
                for path in removed:
                    print(f"removed {path}")
                if not removed:
                    print("nothing to prune")
            return 0

        if args.command == "restore":
            outcome = restore(args.backup, args.target, safety_copy=not args.no_safety_copy, app_stopped=args.app_stopped)
            if args.json:
                print(json.dumps(outcome, indent=2))
            else:
                print(f"restored {outcome['target']}")
                if outcome["safety_copy"]:
                    print(f"previous copy kept at {outcome['safety_copy']}")
                print(f"check    {outcome['facts']['integrity_check']}")
            return 0

        if args.command == "list":
            files = list_backups(args.directory, args.prefix)
            if args.json:
                print(json.dumps([str(p) for p in files], indent=2))
            else:
                for path in files:
                    print(f"{_human_size(path.stat().st_size):>10}  {path.name}")
                if not files:
                    print("no backups found")
            return 0

        if args.command == "drill":
            outcome = drill(args.database, args.workdir)
            if args.json:
                print(json.dumps(outcome, indent=2))
            else:
                print(f"backup   {outcome['backup']}")
                print(f"verify   {'ok' if outcome['verify_ok'] else 'failed'}")
                print(f"rows     {'match' if outcome['tables_match'] else 'MISMATCH'}")
                print(f"tables   {outcome['after']}")
            return 0 if outcome["verify_ok"] and outcome["tables_match"] else 2
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
