import os
import sqlite3
import sys
import uuid
from pathlib import Path

from .sign_out import sign_out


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


def _validate_snapshot(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("Backup snapshot is missing or empty")
    with sqlite3.connect(_readonly_uri(path), uri=True) as database:
        integrity = database.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise ValueError("Backup snapshot failed integrity check")
        counts = _row_counts(database)
    if "sources" not in counts:
        raise ValueError("Backup snapshot is not an Archivum database")
    return counts


def _copy_file(source, target):
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as destination, Path(source).open("rb") as source_file:
        while chunk := source_file.read(1024 * 1024):
            destination.write(chunk)


def _sidecar(path, suffix):
    return path.with_name(path.name + suffix)


def restore_backup(backup, target):
    backup, target = Path(backup), Path(target)
    if backup.resolve(strict=False) == target.resolve(strict=False):
        raise ValueError("Backup and target must be different files")
    expected = _validate_snapshot(backup)
    staging = target.with_name(f".{target.name}.restore-{uuid.uuid4().hex}")
    aside = target.with_name(f".{target.name}.replaced-{uuid.uuid4().hex}")
    moved = []
    try:
        _copy_file(backup, staging)
        with sqlite3.connect(staging) as staged:
            if _row_counts(staged) != expected:
                raise ValueError("Restored snapshot row counts did not match backup")
            # The snapshot may hold devices and passkeys the owner has removed since; none may come back unnoticed.
            sign_out(staged, passkeys=True)
        aside.mkdir(mode=0o700)
        for suffix in ("", "-journal", "-wal", "-shm"):
            current = _sidecar(target, suffix)
            if current.exists():
                saved = aside / current.name
                os.replace(current, saved)
                moved.append((saved, current))
        os.replace(staging, target)
        target.chmod(0o600)
        print("Every browser is signed out and passkeys are removed: sign in with the owner token and add them again.")
        if moved:
            print(f"Set aside existing database at {aside}")
    except Exception:
        if staging.exists():
            staging.unlink()
        for saved, original in reversed(moved):
            if saved.exists():
                os.replace(saved, original)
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
