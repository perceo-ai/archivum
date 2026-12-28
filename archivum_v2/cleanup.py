"""Two cleanups of older facts, each of which one step takes back completely:

- informed: "The owner was informed that X" becomes X.
- credit: "The owner wants X" becomes "Willow wants X" when only the manager Willow can have said so. Where a text mentions
  the owner at all, the manager may have passed on the owner's decision, so the fact stays as it is.

    python -m archivum_v2.cleanup plan DATABASE PLAN.json --kind informed    writes what would change; works on a copy
    python -m archivum_v2.cleanup try DATABASE PLAN.json     applies and undoes the plan on a copy and compares
    python -m archivum_v2.cleanup apply DATABASE PLAN.json
    python -m archivum_v2.cleanup undo DATABASE RUN
    python -m archivum_v2.cleanup runs DATABASE

Stop the server before apply and undo: it keeps some facts in memory. A plan holds real memories: keep it private and
delete it afterwards. Only the owner's own ordinary facts are touched, and only those from texts in which the owner
certainly never spoke. A changed fact keeps its id, and its old text is kept beside it."""
import argparse
import json
import os
import re
import sqlite3
import tempfile
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from .memory import CURRENT, DEFAULT_SCOPE, Memory, timestamp
from .speakers import CHOICE, OWNER, RECOVERED, SUBJECT, is_will, replies, speakers

INFORMED = re.compile(r"The owner was (?:informed|notified|told)(?: (?:on|as of) (?P<day>\d{4}-\d\d-\d\d))?(?: by [^,]{1,60}?)? that (?=\S)")
ADVICE = re.compile(r"\b(?:should|must|ought|recommend\w*|suggest\w*|propos\w*|advis\w*)\b", re.IGNORECASE)  # without its beginning it would read as a rule
OWNERS = re.compile(r"\b(?:owner|your user|the user)\b", re.IGNORECASE)
ORDINARY = "f.scope_id = ? AND f.kind NOT IN ('problem', 'fix')"


def without_informed(fact, texts, who):
    """X for "The owner was informed that X", or None when the fact has to stay as it is."""
    informed = INFORMED.match(fact["text"])
    if not informed or informed["day"] and not fact["occurred_at"]:  # else its only date would be lost
        return None
    new = fact["text"][informed.end():]
    new = new[0].upper() + new[1:]
    return None if is_will(new) or ADVICE.search(new) or len(new.split()) < 3 else new


def credited_to_manager(fact, texts, who, managers):
    """The wish credited to the only manager who can have stated it, or None. `texts` are all texts that did, `who` their speakers.

    This rule was checked on real examples as it is. A wider one needs a new check."""
    names = {name for speaking in who for name in speaking}
    if not is_will(fact["text"]) or len(names) != 1 or not names <= set(managers):
        return None  # also with an automatic message, another agent or a summary
    if any(OWNERS.search(text) or RECOVERED.search(text) or any(CHOICE.search(reply) for reply in replies(text)) for text in texts):
        return None
    [name] = names
    subject = re.match(SUBJECT, fact["text"])
    if subject["name"] not in (None, name):  # "The owner Berlin wants ...": another person's wish
        return None
    new = name[0].upper() + name[1:] + fact["text"][subject.end():]
    return None if re.search(r"\bowner\b", new, re.IGNORECASE) else new


def plan(database, managers=(), kind="informed"):
    """[{id, old, new, sources}] for the current facts, newest first."""
    # A text that is still being read could say the new words later on, and an undo could not tell.
    texts = {row["id"]: row["text"] for row in database.execute("SELECT id, text FROM sources WHERE scope_id = ? AND status = 'done'", (DEFAULT_SCOPE,))}
    who = {source_id: speakers(text, None, managers) for source_id, text in texts.items()}
    stated = defaultdict(set)  # also what stated an older copy of the same words
    for text, source_id in database.execute(f"SELECT f.text, s.source_id FROM facts f JOIN fact_sources s ON s.fact_id = f.id WHERE {ORDINARY}", (DEFAULT_SCOPE,)):
        stated[text.lower()].add(source_id)
    stored = {row[0].lower() for row in database.execute("SELECT text FROM facts")}
    changes = []
    for fact in database.execute(f"SELECT f.* FROM facts f WHERE {ORDINARY} AND {CURRENT} ORDER BY f.recorded_at DESC, f.id", (DEFAULT_SCOPE,)).fetchall():
        sources = stated[fact["text"].lower()]
        # A note, an unclear text or a correction has no certain speaker and counts as the owner's.
        if not sources or any(not who.get(source_id) or OWNER in who[source_id] for source_id in sources):
            continue
        behind = [texts[source_id] for source_id in sources], [who[source_id] for source_id in sources]
        new = without_informed(fact, *behind) if kind == "informed" else credited_to_manager(fact, *behind, managers)
        if not new or new.lower() in stored:  # else two facts would become one
            continue
        stored.add(new.lower())
        changes.append({"id": fact["id"], "old": fact["text"], "new": new, "sources": sorted(sources)})
    return changes


def reindex(memory, database, fact_ids):
    """Their words are other ones now: drop them from both indexes, so that they are added again."""
    changed = set(fact_ids)
    database.executemany("DELETE FROM facts_fts WHERE rowid = ?", [(row[0],) for row in database.execute("SELECT rowid, fact_id FROM facts_fts") if row[1] in changed])
    database.executemany("DELETE FROM fact_vectors WHERE fact_id = ?", [(fact_id,) for fact_id in changed])
    memory._vector_version = next(memory._versions)
    memory._sync_index(database)


def apply(memory, changes):
    """Make the planned changes, all or none. Returns the run and what was done. A fact that is no longer current or as planned stays as it is."""
    run, now, done = uuid.uuid4().hex[:12], timestamp(), Counter()
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        for change in changes:
            fact = database.execute(f"SELECT f.text FROM facts f WHERE f.id = ? AND {ORDINARY} AND {CURRENT}", (change["id"], DEFAULT_SCOPE)).fetchone()
            stated = {row[0] for row in database.execute("SELECT s.source_id FROM facts f JOIN fact_sources s ON s.fact_id = f.id WHERE f.scope_id = ? AND f.text = ? COLLATE NOCASE",
                                                         (DEFAULT_SCOPE, change["old"]))}
            taken = database.execute("SELECT 1 FROM facts WHERE scope_id = ? AND text = ? COLLATE NOCASE", (DEFAULT_SCOPE, change["new"])).fetchone()
            if not fact or fact["text"] != change["old"] or stated - set(change["sources"]) or taken or database.execute(
                    "SELECT 1 FROM fact_sources s JOIN sources t ON t.id = s.source_id WHERE s.fact_id = ? AND t.status != 'done'", (change["id"],)).fetchone():
                done["left alone"] += 1  # among others when another text says it by now, perhaps the owner's
                continue
            database.execute("INSERT INTO reworded_facts VALUES (?, ?, ?, ?, ?, ?)",
                             (change["id"], run, change["old"], change["new"], json.dumps(sources_of(database, change["id"])), now))
            database.execute("UPDATE facts SET text = ? WHERE id = ?", (change["new"], change["id"]))
            done["changed"] += 1
        reindex(memory, database, [change["id"] for change in changes])
    return run, dict(done)


def sources_of(database, fact_id):
    return [row[0] for row in database.execute("SELECT source_id FROM fact_sources WHERE fact_id = ? ORDER BY source_id", (fact_id,))]


def reword_back(database, row):
    """Give a fact its old words again. What later texts said in the new words becomes a fact of its own. Returns the changed facts' ids."""
    fact = database.execute("SELECT * FROM facts WHERE id = ?", (row["fact_id"],)).fetchone()
    if fact["text"] != row["new_text"]:
        return []
    now, then = sources_of(database, fact["id"]), set(json.loads(row["sources"]))
    first, later = [source_id for source_id in now if source_id in then], [source_id for source_id in now if source_id not in then]
    if not first:
        return []  # the texts with the old words were deleted, and those words with them
    database.execute("UPDATE facts SET text = ?, source_id = ? WHERE id = ?",
                     (row["old_text"], fact["source_id"] if fact["source_id"] in first else first[0], fact["id"]))
    following = database.execute("SELECT id, text FROM facts WHERE supersedes = ?", (fact["id"],)).fetchone()
    if following and following["text"].lower() == row["new_text"].lower():
        # A later text said the new words with a newer date. That is no new version of the old words: both are current.
        database.execute("UPDATE facts SET supersedes = NULL WHERE id = ?", (following["id"],))
        own = following["id"]
        following = None
        for source_id in later:
            database.execute("INSERT OR IGNORE INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (fact["scope_id"], own, source_id))
    elif later:
        own = uuid.uuid4().hex
        values = {**dict(fact), "id": own, "source_id": later[0], "supersedes": fact["id"] if following else None}
        database.execute(f"INSERT INTO facts({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
        if following:  # what replaced the fact replaced both
            database.execute("UPDATE facts SET supersedes = ? WHERE id = ?", (own, following["id"]))
        database.executemany("INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", [(fact["scope_id"], own, source_id) for source_id in later])
    else:
        return [fact["id"]]
    for source_id in later:
        database.execute("DELETE FROM fact_sources WHERE fact_id = ? AND source_id = ?", (fact["id"], source_id))
        database.execute("UPDATE OR IGNORE put_together SET fact_id = ? WHERE fact_id = ? AND source_id = ?", (own, fact["id"], source_id))
    return [fact["id"], own]


def undo(memory, run):
    """Take back a whole run. Returns how many facts were restored. What later texts or corrections said stays."""
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        reworded = database.execute("SELECT * FROM reworded_facts WHERE run = ?", (run,)).fetchall()
        if not reworded:
            raise ValueError("unknown run, or already undone")
        later = database.execute("SELECT other.run FROM reworded_facts r JOIN reworded_facts other ON other.fact_id = r.fact_id AND other.rowid > r.rowid "
                                 "WHERE r.run = ?", (run,)).fetchone()
        if later:
            raise ValueError(f"undo the later run {later[0]} first: it changed the same facts")
        changed = [ids for row in reworded if (ids := reword_back(database, row))]
        database.execute("DELETE FROM reworded_facts WHERE run = ?", (run,))
        reindex(memory, database, [fact_id for ids in changed for fact_id in ids])
    return len(changed)


def contents(database):
    """What a run and its undoing must leave as it was: every row of every table that holds memories or how they are linked."""
    tables = ("sources", "facts", "fact_sources", "replacements", "replacement_sources", "restored_facts", "put_together")
    rows = {table: sorted(map(repr, map(tuple, database.execute(f"SELECT * FROM {table}")))) for table in tables}
    rows["index"] = sorted(map(repr, map(tuple, database.execute("SELECT fact_id, scope_id, text, topic FROM facts_fts"))))
    rows["current"] = sorted(row[0] for row in database.execute(f"SELECT id FROM facts f WHERE {CURRENT}"))
    return rows


@contextmanager
def copied(path):
    """A private copy of the database, for work that must not touch the real one. Its tables are those of this version."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "copy.sqlite"
        copy.touch(0o600)
        with sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True) as source, sqlite3.connect(copy) as target:
            source.backup(target)
        yield Memory(copy)


def try_on_copy(path, changes):
    """Apply and undo on a copy of the database. Returns what was done and the tables that differ afterwards (none, when all is well)."""
    with copied(path) as memory:
        with memory.connect() as database:
            before = contents(database)
        run, done = apply(memory, changes)
        with memory.connect() as database:
            during = contents(database)
            waiting = database.execute("SELECT COUNT(*) FROM entities WHERE dirty = 1").fetchone()[0]
        restored = undo(memory, run)
        with memory.connect() as database:
            after = contents(database)
    return {"done": done, "current before": len(before["current"]), "current during": len(during["current"]), "summaries to write again": waiting, "restored": restored,
            "different afterwards": [table for table in before if before[table] != after[table]]}


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("plan", "try", "apply", "undo", "runs"))
    parser.add_argument("database", type=Path)
    parser.add_argument("what", nargs="?", help="the plan's file, or the run to undo")
    parser.add_argument("--kind", choices=("informed", "credit"), help="with plan: which cleanup")
    args = parser.parse_args(arguments)
    if not args.database.is_file():
        parser.error("no such database")
    if args.action != "runs" and not args.what:
        parser.error("name the plan's file or the run")
    if (args.action == "plan") != bool(args.kind):
        parser.error("plan needs --kind, and nothing else takes it")
    if args.action == "plan":
        with copied(args.database) as memory, memory.connect() as database:
            changes = plan(database, tuple(filter(None, map(str.strip, os.environ.get("ARCHIVUM_MANAGERS", "").split(",")))), args.kind)
        with os.fdopen(os.open(args.what, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            json.dump(changes, file, ensure_ascii=False)
        print(f"{len(changes)} facts would change")
    elif args.action == "runs":
        with Memory(args.database).connect() as database:
            for row in database.execute("SELECT run, MIN(reworded_at), COUNT(*) FROM reworded_facts GROUP BY run ORDER BY MIN(rowid)"):
                print(*row)
    elif args.action == "undo":
        print(f"{undo(Memory(args.database), args.what)} facts restored")
    else:
        changes = json.loads(Path(args.what).read_text())
        if args.action == "try":
            print(json.dumps(try_on_copy(args.database, changes), indent=1))
        else:
            run, done = apply(Memory(args.database), changes)
            print(f"run {run}: {done}")


if __name__ == "__main__":
    main()
