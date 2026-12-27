import argparse
import json
import os
import sys
from pathlib import Path

from .memory import Memory


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python -m archivum_v2.bootstrap", description="Create the owner token. It is printed once.")
    parser.add_argument("--replace-owner", action="store_true",
                        help="when the owner token is lost: revoke the owner's tokens, sign every browser out, remove all passkeys and print a new token")
    options = parser.parse_args(arguments)
    database = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if options.replace_owner and not database.is_file():
        raise SystemExit(f"{database} does not exist. Set ARCHIVUM_DB as for the server.")
    print(json.dumps(Memory(database).issue_client("owner", "owner", bootstrap=True, replace_owner=options.replace_owner)))
    if options.replace_owner:
        print("The old owner tokens, console sessions and passkeys no longer work. Agent tokens still do: check them under Agents.", file=sys.stderr)


if __name__ == "__main__":
    main()
