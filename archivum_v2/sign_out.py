"""Server command: sign every browser out of the console, and optionally remove every passkey.

It works on the database file directly, without upgrading it, so it is also safe to run after a rollback.
A running server notices at once. The owner token still works afterwards.
"""

import argparse
import os
import sqlite3
from pathlib import Path


def sign_out(database, passkeys=False):
    """Clear sessions and open links (and passkeys if asked); returns how many sessions and passkeys went."""
    def clear(table):
        if not database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
            return 0
        return database.execute(f"DELETE FROM {table}").rowcount

    clear("web_links")
    return clear("web_sessions"), clear("web_passkeys") if passkeys else 0


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python -m archivum_v2.sign_out", description="Sign every browser out of the Archivum console.")
    parser.add_argument("--passkeys", action="store_true", help="also remove every passkey; sign in with the owner token and add new ones")
    options = parser.parse_args(arguments)
    path = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not path.is_file():
        raise SystemExit("Database does not exist")
    database = sqlite3.connect(path, timeout=30)
    try:
        with database:
            sessions, removed = sign_out(database, options.passkeys)
    finally:
        database.close()
    print(f"Signed out {sessions} browsers." + (f" Removed {removed} passkeys." if options.passkeys else ""))


if __name__ == "__main__":
    main()
