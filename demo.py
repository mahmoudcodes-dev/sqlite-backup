"""Show why copying a live WAL database is not a backup.

Run: python demo/torn_copy.py
Exit code 0 means the copy was complete (it will not be, and that is the point).
"""

import shutil
import sqlite3
import tempfile
from pathlib import Path


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="torn-copy-"))
    db = work / "app.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE checks (id INTEGER PRIMARY KEY, url TEXT)")
    conn.executemany(
        "INSERT INTO checks (url) VALUES (?)",
        [(f"https://example.com/{i}",) for i in range(1000)],
    )
    conn.commit()  # committed, but the pages still live in app.db-wal

    copy = work / "app-copy.db"
    shutil.copyfile(db, copy)  # the "backup"

    live_rows = conn.execute("SELECT count(*) FROM checks").fetchone()[0]
    conn.close()

    try:
        copied = sqlite3.connect(copy)
        copied_rows = copied.execute("SELECT count(*) FROM checks").fetchone()[0]
        copied.close()
    except sqlite3.Error as exc:
        copied_rows = 0
        print(f"opening the copy failed: {exc}")

    for suffix in ("-wal", "-shm"):
        sidecar = copy.with_name(copy.name + suffix)
        if sidecar.exists():
            sidecar.unlink()

    print(f"rows in the live database : {live_rows}")
    print(f"rows in the copied file   : {copied_rows}")
    print(f"missing                   : {live_rows - copied_rows}")
    print(f"files in {work}: {sorted(p.name for p in work.iterdir())}")
    return 0 if copied_rows == live_rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
