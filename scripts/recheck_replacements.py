"""Ask today's question again about replacements that were made earlier. Changes nothing, prints only counts.

Usage, with the server's own settings in the environment (make a backup first):
    python scripts/recheck_replacements.py list    DATABASE LIST --before 2026-12-28T15:00:00+00:00
    python scripts/recheck_replacements.py ask     DATABASE LIST ANSWERS
    python scripts/recheck_replacements.py counts  LIST ANSWERS

The database is only ever opened for reading. LIST and ANSWERS hold ids and verdicts, never what a fact
says. The model answers one request at a time, so this takes at most a tenth of its time and stops when
the queue of waiting texts grows. Started again, it goes on with the pairs that have no answer yet.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from archivum_v2.extraction import Extractor, parse_extra_body  # noqa: E402
from archivum_v2.memory import DEFAULT_SCOPE, RECORD_AGENT  # noqa: E402
from archivum_v2.replacing import CHECKS_PER_REQUEST, may_be_past, moment  # noqa: E402

PAUSE = 9  # times as long as the last request took: a tenth of the time at most
MORE_WAITING = 20  # texts more than at the start
FAILURES = 3  # in a row
VERDICTS = ("still a replacement", "doubtful", "not answered", "changed since")

# A private fact that replaced one with another text, unless the owner or a record said so.
REPLACEMENTS = """
    SELECT f.id AS fact_id, old.id AS old_id, f.text AS new, f.occurred_at AS new_date, old.text AS old, old.occurred_at AS old_date,
           r.fact_id IS NOT NULL AS checked, COALESCE(r.replaced_at, f.recorded_at) AS replaced_at
    FROM facts f JOIN facts old ON old.id = f.supersedes JOIN sources s ON s.id = f.source_id
    LEFT JOIN replacements r ON r.fact_id = f.id AND r.old_id = old.id
    WHERE f.scope_id = ? AND old.scope_id = f.scope_id AND f.text != old.text COLLATE NOCASE
      AND f.kind NOT IN ('problem', 'fix') AND old.kind NOT IN ('problem', 'fix') AND s.agent NOT IN ('owner', ?)
"""


def reading(path):
    database = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    database.row_factory = sqlite3.Row
    return closing(database)


def replacements(path):
    with reading(path) as database:
        return {(row["fact_id"], row["old_id"]): row for row in database.execute(REPLACEMENTS + "ORDER BY replaced_at, f.id", (DEFAULT_SCOPE, RECORD_AGENT))}


def waiting(path):
    with reading(path) as database:
        return database.execute("SELECT COUNT(*) FROM sources WHERE status != 'done'").fetchone()[0]


def lines(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()] if Path(path).exists() else []


def private(path, flags):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600), "w")


def write_list(database, path, before):
    """List the replacements made before `before`. Returns how many."""
    limit = moment(before)
    if not limit:
        raise ValueError("--before must be a time")
    rows = [row for row in replacements(database).values() if moment(row["replaced_at"]) < limit]
    with private(path, os.O_EXCL) as file:
        for row in rows:
            file.write(json.dumps({"fact_id": row["fact_id"], "old_id": row["old_id"], "checked": bool(row["checked"]),
                                   "undated": may_be_past(row["new"], row["new_date"])}) + "\n")
    return len(rows)


def verdicts(path):
    return {(answer["fact_id"], answer["old_id"]): answer["verdict"] for answer in lines(path)}  # the last one counts


def ask(database, listed, answers, model, more_waiting=MORE_WAITING, group=CHECKS_PER_REQUEST, clock=time.monotonic, sleep=time.sleep):
    """Ask about every listed pair that has no answer yet. Returns why it ended."""
    given = verdicts(answers)
    left = [key for key in ((row["fact_id"], row["old_id"]) for row in lines(listed)) if given.get(key, "not answered") == "not answered"]
    at_start, failed, pause = waiting(database), 0, 0
    with private(answers, os.O_APPEND) as file:
        def note(keys, verdict):
            for (fact_id, old_id), found in zip(keys, verdict):
                file.write(json.dumps({"fact_id": fact_id, "old_id": old_id, "verdict": found}) + "\n")
            file.flush()

        while left:
            sleep(pause)
            more = waiting(database) - at_start
            if more > more_waiting:
                return f"stopped: {more} more texts wait than at the start"
            now = replacements(database)
            gone = [key for key in left if key not in now]  # undone, corrected or deleted meanwhile
            note(gone, ["changed since"] * len(gone))
            left = [key for key in left if key in now]
            asked, left = left[:group], left[group:]
            if not asked:
                break
            started = clock()
            try:
                reasons = model.confirm([{field: now[key][field] for field in ("old", "old_date", "new", "new_date")} for key in asked])
                failed = 0
            except Exception as error:  # its name only: a message could hold what was asked
                print(f"request failed: {type(error).__name__}", file=sys.stderr)
                reasons, failed = [None] * len(asked), failed + 1
            note(asked, ["not answered" if reason is None else "still a replacement" if reason else "doubtful" for reason in reasons])
            if failed == FAILURES:
                return f"stopped: {FAILURES} requests failed in a row"
            pause = PAUSE * (clock() - started)
    return "every pair was asked"


def counts(listed, answers):
    """How many listed pairs got which verdict: all, those without a recorded check, and those whose newer fact has
    no date and does not say that it holds now, which by today's rules could not replace anything."""
    rows, given = lines(listed), verdicts(answers)

    def count(chosen):
        found = [given.get((row["fact_id"], row["old_id"]), "not asked") for row in chosen]
        return {"listed": len(found), **{verdict: found.count(verdict) for verdict in (*VERDICTS, "not asked")}}
    return {"all": count(rows), "never checked before": count([row for row in rows if not row["checked"]]),
            "newer fact without a date": count([row for row in rows if row["undated"]])}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, paths in (("list", ("database", "list")), ("ask", ("database", "list", "answers")), ("counts", ("list", "answers"))):
        command = commands.add_parser(name)
        for path in paths:
            command.add_argument(path, type=Path)
        if name == "list":
            command.add_argument("--before", required=True)
    options = parser.parse_args()
    if options.command == "list":
        print(f"{write_list(options.database, options.list, options.before)} replacements listed")
        return
    if options.command == "ask":
        setting = lambda name: os.environ.get(f"ARCHIVUM_LLM_{name}", "")  # noqa: E731
        model = Extractor(setting("BASE_URL"), setting("API_KEY"), setting("MODEL"), parse_extra_body(setting("EXTRA_BODY")))
        print(ask(options.database, options.list, options.answers, model))
    print(json.dumps(counts(options.list, options.answers), indent=2))


if __name__ == "__main__":
    main()
