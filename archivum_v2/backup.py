import os
import sys
from pathlib import Path

from .memory import Memory


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m archivum_v2.backup /path/to/new-backup.sqlite")
    source = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not source.is_file():
        raise SystemExit("Database does not exist")
    Memory(source).backup(Path(sys.argv[1]).expanduser())
    print("Backup created. Protect it like the original database.")


if __name__ == "__main__":
    main()
