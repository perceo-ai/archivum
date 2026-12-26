import os
import sqlite3
import sys
from pathlib import Path


def _readonly_uri(path):
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _row_counts(database):
    tables = [
        row[0]
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {table: database.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}


def restore_backup(backup, target):
    backup, target = Path(backup), Path(target)
    for suffix in ("", "-journal", "-wal", "-shm"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with backup.open("rb") as source, target.open("wb") as destination:
            while chunk := source.read(1024 * 1024):
                destination.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m archivum_v2.backup /path/to/new-backup.sqlite")
    source = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not source.is_file():
        raise SystemExit("Database does not exist")
    target = Path(sys.argv[1]).expanduser()
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with sqlite3.connect(_readonly_uri(source), uri=True) as database, sqlite3.connect(target) as destination:
            expected = _row_counts(database)
            database.backup(destination)
            if _row_counts(destination) != expected:
                raise RuntimeError("Backup row counts did not match source")
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print("Backup created. Protect it like the original database.")


if __name__ == "__main__":
    main()
