"""Owner command: delete everything session search has stored, for every audience.

    ARCHIVUM_DB=/path/to/brain.sqlite uv run python -m archivum_v2.delete_session_text --yes

Removes the searchable messages and tool errors and their search indexes. Captured sources, facts,
problems and fixes stay. It cannot reach backups, copies, or captures still queued on a machine.
"""
import argparse
import os
from pathlib import Path

from .memory import Memory
from .transcripts import Transcripts


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--yes", action="store_true", help="delete; without it, only say what would be deleted")
    chosen = parser.parse_args(arguments)
    database = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not database.is_file():
        parser.error(f"no database at {database}")
    transcripts = Transcripts(Memory(database))
    if not chosen.yes:
        print(f"{transcripts.count()} stored messages and tool errors would be deleted from {database}. Run again with --yes.")
        raise SystemExit(1)
    print(f"Deleted {transcripts.delete_all()} stored messages and tool errors from {database}. Backups are not changed.")


if __name__ == "__main__":
    main()
