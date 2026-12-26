import os
import sqlite3
import sys
from pathlib import Path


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
        with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as database, sqlite3.connect(target) as destination:
            database.backup(destination)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print("Backup created. Protect it like the original database.")


if __name__ == "__main__":
    main()
