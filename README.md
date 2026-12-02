# sqlite-backup

An educational Python CLI for consistent SQLite snapshots, integrity checks, retention and restore drills. Built with AI assistance for Mahmoud Codes. Runtime and tests use only Python's standard library.

## Run

Python 3.9 or newer:

```sh
python sqlite_backup.py backup app.db --to backups --keep 14
python sqlite_backup.py list backups
python sqlite_backup.py verify backups/backup-TIMESTAMP.sqlite3
python sqlite_backup.py drill app.db
```

Try `python demo.py` to see a reproducible failure: copying just the main file of an open WAL-mode database misses committed data. The demonstration intentionally exits 1 when the copy is incomplete. This does not mean every file copy is broken; an offline copy after a clean shutdown is a different case.

## Restore: stop the app first

Close every connection to the target database before restoring. This CLI cannot prove other processes have closed it. `--app-stopped` is your confirmation, not an automatic shutdown or lock. It refuses a target with WAL/SHM/journal sidecars rather than deleting them, because they might contain committed data. Do not delete those files to bypass the refusal. Close SQLite cleanly, or investigate with a database administrator.

```sh
# AFTER the application and all database connections are stopped:
python sqlite_backup.py restore backups/backup-TIMESTAMP.sqlite3 --to app.db --app-stopped
```

The CLI verifies the backup, stages and checks the replacement, saves the old main file as a `.pre-restore-*` copy by default, then uses `os.replace` in the target directory. That gives an atomic filename replacement on supported local filesystems, not guaranteed power-loss durability. Do not use it as a live database hot-swap. There is no protection against another process reopening the target after your confirmation.

## What is checked

- Snapshots use SQLite's online backup API, including committed WAL data. Writers can generally continue, but backup and writes can briefly contend; a constantly busy source can delay completion.
- Each snapshot is converted to DELETE journal mode so the closed snapshot is a self-contained file.
- A JSON manifest records SHA-256, size and SQLite metadata.
- `verify` compares the digest and runs `PRAGMA integrity_check`. The unsigned manifest detects accidental changes, not an attacker who can replace both files. Integrity checks do not prove application-level correctness.
- `prune` considers only regular `.sqlite3` files with manifests that pass verification, sorted by filename. Use one prefix per database. Timestamp names use UTC; custom timestamps must preserve chronological order. Invalid snapshots are left for inspection.
- `drill` compares table row counts from the snapshot with a restored copy, not the changing live source. Matching counts do not prove that every field or application behavior is correct. The drill leaves its output directory for inspection.
- Store copies off the server too. Retention on the same disk is not disaster recovery. Backups are not encrypted by this tool. Protect the directory and its permissions.

## Scheduling

```cron
15 * * * * cd /opt/sqlite-backup && python3 sqlite_backup.py backup /srv/app/app.db --to /srv/backups --keep 48
30 3 * * * cd /opt/sqlite-backup && python3 sqlite_backup.py drill /srv/app/app.db >> /var/log/sqlite-drill.log 2>&1
```

Monitor the exit code and available disk space. Pick retention and drill cleanup for your own workload. A same-host daily drill complements off-host backups, it does not replace them.

## Tests

```sh
python -m unittest discover -s . -p 'test_*.py' -v
```

CI runs the tests and a restore drill on Python 3.9, 3.11 and 3.12.

## License

MIT, see LICENSE.
