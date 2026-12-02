import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import sqlite_backup as core


def make_db(path, rows=50, wal=True):
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE checks (id INTEGER PRIMARY KEY, url TEXT, ok INTEGER)")
    conn.executemany(
        "INSERT INTO checks (url, ok) VALUES (?, ?)",
        [(f"https://example.com/{i}", i % 2) for i in range(rows)],
    )
    conn.commit()
    return conn


class BackupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.db = self.dir / "app.db"
        self.out = self.dir / "backups"

    def tearDown(self):
        self._tmp.cleanup()

    def test_backup_writes_file_and_manifest(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        self.assertTrue(result.path.is_file())
        manifest = json.loads(core.manifest_path(result.path).read_text())
        self.assertEqual(manifest["sha256"], core.sha256_file(result.path))
        self.assertEqual(manifest["integrity_check"], "ok")
        self.assertEqual(manifest["page_count"], manifest["size_bytes"] // manifest["page_size"])

    def test_backup_is_consistent_while_a_writer_is_open(self):
        conn = make_db(self.db, rows=10)
        result = core.backup(self.db, self.out)
        conn.execute("INSERT INTO checks (url, ok) VALUES ('later', 1)")
        conn.commit()
        conn.close()
        self.assertEqual(core.table_counts(result.path), {"checks": 10})
        self.assertTrue(core.verify(result.path)["ok"])

    def test_backup_is_not_left_in_wal_mode(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        conn = sqlite3.connect(result.path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode.lower(), "delete")

    def test_verify_detects_tampering(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        data = bytearray(result.path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        result.path.write_bytes(bytes(data))
        report = core.verify(result.path)
        self.assertFalse(report["ok"])
        self.assertIn("sha256", report["reason"])

    def test_verify_requires_manifest(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        core.manifest_path(result.path).unlink()
        report = core.verify(result.path)
        self.assertFalse(report["ok"])
        self.assertIn("manifest", report["reason"])

    def test_prune_keeps_newest(self):
        make_db(self.db).close()
        names = []
        for stamp in ("20260101-000000", "20260102-000000", "20260103-000000", "20260104-000000"):
            names.append(core.backup(self.db, self.out, timestamp=stamp).path.name)
        removed = core.prune(self.out, 2)
        remaining = [p.name for p in core.list_backups(self.out)]
        self.assertEqual(remaining, names[-2:])
        self.assertEqual([p.name for p in removed], names[:2])
        self.assertFalse(core.manifest_path(self.out / names[0]).exists())

    def test_prune_rejects_zero(self):
        with self.assertRaises(core.BackupError):
            core.prune(self.out, 0)

    def test_backup_with_keep_prunes_in_one_call(self):
        make_db(self.db).close()
        for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
            core.backup(self.db, self.out, timestamp=stamp, keep=2)
        self.assertEqual(len(core.list_backups(self.out)), 2)

    def test_restore_replaces_database_and_keeps_safety_copy(self):
        make_db(self.db, rows=50).close()
        result = core.backup(self.db, self.out)
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM checks")
        conn.commit()
        conn.close()
        outcome = core.restore(result.path, self.db, timestamp="20260101-000000", app_stopped=True)
        self.assertEqual(core.table_counts(self.db), {"checks": 50})
        self.assertIsNotNone(outcome["safety_copy"])
        self.assertTrue(Path(outcome["safety_copy"]).is_file())
        self.assertFalse(Path(str(self.db) + ".restoring").exists())

    def test_restore_refuses_wal_sidecars(self):
        make_db(self.db, rows=5).close()
        result = core.backup(self.db, self.out)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db) + suffix).write_bytes(b"stale")
        with self.assertRaises(core.BackupError):
            core.restore(result.path, self.db, safety_copy=False, app_stopped=True)
        for suffix in ("-wal", "-shm"):
            self.assertTrue(Path(str(self.db) + suffix).exists())

    def test_restore_refuses_a_corrupt_backup(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        data = bytearray(result.path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        result.path.write_bytes(bytes(data))
        with self.assertRaises(core.BackupError):
            core.restore(result.path, self.dir / "restored.db")

    def test_drill_matches_row_counts(self):
        make_db(self.db, rows=12).close()
        outcome = core.drill(self.db, self.dir / "work")
        self.assertTrue(outcome["verify_ok"])
        self.assertTrue(outcome["tables_match"])
        self.assertEqual(outcome["after"], {"checks": 12})

    def test_restore_requires_app_stopped(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        with self.assertRaises(core.BackupError):
            core.restore(result.path, self.db)

    def test_retention_leaves_unmanaged_database_alone(self):
        make_db(self.db).close()
        self.out.mkdir()
        other = self.out / "aaa.sqlite3"
        other.write_bytes(b"not a managed backup")
        for stamp in ("20260101-000000", "20260102-000000"):
            core.backup(self.db, self.out, timestamp=stamp)
        core.prune(self.out, 1)
        self.assertTrue(other.exists())

    def test_invalid_manifest_fails_cleanly(self):
        make_db(self.db).close()
        result = core.backup(self.db, self.out)
        core.manifest_path(result.path).write_text("[]")
        self.assertFalse(core.verify(result.path)["ok"])

    def test_invalid_keep_does_not_write_a_backup(self):
        make_db(self.db).close()
        with self.assertRaises(core.BackupError):
            core.backup(self.db, self.out, keep=0)
        self.assertFalse(self.out.exists())

    def test_quoted_table_name(self):
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE "a""b" (id INTEGER)')
        conn.commit()
        conn.close()
        self.assertEqual(core.table_counts(self.db), {'a"b': 0})

    def test_drill_uses_snapshot_not_later_live_rows(self):
        from unittest.mock import patch
        make_db(self.db, rows=7).close()
        original = core.restore
        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            conn = sqlite3.connect(self.db)
            conn.execute("INSERT INTO checks (url, ok) VALUES ('later', 1)")
            conn.commit()
            conn.close()
            return result
        with patch.object(core, "restore", changed):
            result = core.drill(self.db, self.dir / "work")
        self.assertTrue(result["tables_match"])
        self.assertEqual(result["before"], {"checks": 7})


class CliTests(unittest.TestCase):
    def test_cli_backup_verify_drill(self):
        from sqlite_backup import main

        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "app.db"
            make_db(db).close()
            self.assertEqual(main(["backup", str(db), "--to", str(Path(tmp) / "b")]), 0)
            backup_file = core.list_backups(Path(tmp) / "b")[0]
            self.assertEqual(main(["verify", str(backup_file)]), 0)
            self.assertEqual(main(["drill", str(db)]), 0)


if __name__ == "__main__":
    unittest.main()
