"""Owner command: record or withdraw a member's agreement to company session search.

    ARCHIVUM_DB=/path/to/brain.sqlite uv run python -m archivum_v2.search_agreement agree alice

Only what a member says from the moment they agree becomes searchable. Withdrawing hides all of it at
once, and agreeing again does not bring it back. Hidden messages stay in the database. The server
need not be stopped. Facts are not affected.
"""
import argparse
import os
from pathlib import Path

from .memory import DEFAULT_USER, Memory
from .transcripts import Transcripts


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in (("agree", "record that a member agreed"), ("withdraw", "withdraw a member's agreement"), ("list", "show who agreed, and since when")):
        action = actions.add_parser(name, help=text)
        if name != "list":
            action.add_argument("member", help="the member's handle")
    chosen = parser.parse_args(arguments)
    database = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not database.is_file():
        parser.error(f"no database at {database}")
    memory = Memory(database)
    transcripts = Transcripts(memory)
    agreed = transcripts.agreements()
    if chosen.action == "list":
        print("\n".join(f"{member} since {since}" for member, since in agreed.items()) or "Nobody has agreed.")
        return
    states = {user["id"]: user["state"] for user in memory.users() if user["id"] != DEFAULT_USER}
    if chosen.member not in states:
        parser.error(f"no company member {chosen.member}")
    if chosen.action == "withdraw":
        transcripts.withdraw(chosen.member)
        print(f"{chosen.member}'s sessions are hidden from company search.")
    elif states[chosen.member] != "active":
        parser.error(f"{chosen.member} is disabled")
    elif chosen.member in agreed:  # a new date would hide what is already searchable
        print(f"{chosen.member} already agreed, since {agreed[chosen.member]}.")
    else:
        transcripts.consent(chosen.member)
        print(f"{chosen.member}'s shared turns can become searchable from now on.")


if __name__ == "__main__":
    main()
