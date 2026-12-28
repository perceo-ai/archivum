"""A cleanup of facts stored before newer rules, which one step takes back completely.

    python -m archivum_v2.cleanup plan DATABASE PLAN.json        writes what would change; works on a copy
    python -m archivum_v2.cleanup try DATABASE PLAN.json         applies and undoes the plan on a copy and compares
    python -m archivum_v2.cleanup apply DATABASE PLAN.json --kinds credit,informed
    python -m archivum_v2.cleanup undo DATABASE RUN
    python -m archivum_v2.cleanup runs DATABASE

Stop the server before apply and undo: it keeps some facts in memory. A plan holds real memories: keep it private and
delete it afterwards. Only the owner's own ordinary facts are touched. A changed fact keeps its id, and its old text and
topic are kept beside it; a hidden fact stays stored. Every change belongs to a run, and undoing the run restores all of it."""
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
from .speakers import OWNER, credited, is_will, speakers

KINDS = {
    "naming": "only from requests to name a chat: hide",
    "repeat": "the same words and date as a newer fact: hide",
    "progress": "nothing but progress talk: hide",
    "credit": "a wish of the owner from texts in which they never spoke: credit it to who did",
    "informed": "\"The owner was informed that X\" from texts in which they never spoke: only X",
}
NAMING = re.compile(r"(?:\[[^\]\n]*\] )?user: Name a coding task from the request")
INFORMED = re.compile(r"The owner was (?:informed|notified|told)(?: (?:on|as of) (?P<day>\d{4}-\d\d-\d\d))?(?: by [^,]{1,60}?)? that (?=\S)")
NAMES = r"((?:[A-Z][\w-]* ){1,3})"
# The name of a project, only where it can be nothing else.
NAMED = re.compile(rf"\b(?:[Tt]he owner's project|project) {NAMES}|{NAMES}(?=(?:PRs?|pull requests?) #\d|chat\b)|\b(?:for|in) (?:the )?{NAMES}(?=project\b)")
REQUEST = r"\b(?:PRs?|[Pp]ull requests?) #\d+(?:(?:, and|,| and) #\d+)*(?![\w.]*\w)"
# What can be said about how far work is, each with the word that stands for it in WORDS.
PARTS = [(re.compile(pattern), f" {word} ") for pattern, word in (
    (r"(?:,? (?:as of|on|at))? \d{4}-\d\d-\d\d(?:T[\d:.]+Z?)?(?: at \d\d:\d\d(?: UTC)?)?(?![\w-])", "<date>"),
    (REQUEST, "<request>"),
    (r"\b(?:at |as )?commit [0-9a-f]{7,40}\b", "<commit>"),
    (r"\b(?:is|are|has|have)(?: still)? not(?: yet)?(?: been)? (?:merged|deployed)(?:,? (?:or|and|nor) (?:merged|deployed))?(?: yet)?\b", "<state>"),
    (r"\b(?:waiting for|awaiting) (?:(?:the|a|an|its|the owner's) )?(?:approval|review|CI|checks)(?: (?:before merging|to merge|to be merged))?\b", "<state>"),
    (r"\bready for review\b|\b(?:needs|needed|is waiting for) a rebase\b|\b(?:in|under) review\b|\bin progress\b|\bfinished its turn\b", "<state>"),
    (r"\b(?:the |a |its )?review (?:of|for) (?=<request>|\s)", "review "),
)]
COUNT = re.compile(r"\b(?:(\d[\d,]*) (?:of|out of) (?:the )?)?(\d[\d,]*) (?:tests|checks)\b")
STATE = set("pass passes passed passing green running finished pushed merged rebased open draft pending <state>".split())
WORDS = STATE | set("""<date> <request> <commit> <count> a again all an and are as at been both but chat ci currently for had has have in is it its now of on
    project review still test tests that the their they was were which while with yet checks""".split())
# Without a number, only words like these tell a state of today from how a project works.
TODAY = {"<date>", "now", "still", "currently", "yet"}


def is_progress(text, topic=None):
    """Whether a fact says nothing but how far a pull request, a test run or a chat is. In doubt it does not."""
    text = INFORMED.sub("", text.strip(), count=1).removesuffix(".")
    kind, _, rest = (topic if isinstance(topic, str) else "").partition(":")
    if kind in ("owner", "person"):
        return False
    names = set(re.findall(r"\w+", rest.partition(":")[0].lower())) if kind == "project" else set()
    for found in NAMED.finditer(text):
        names |= set(re.findall(r"\w+", (found[1] or found[2] or found[3]).lower()))
    text = re.sub(r"\b[Tt]he owner's project ", "", f" {text}")
    if any(passed and passed != whole or not int(whole.replace(",", "")) for passed, whole in COUNT.findall(text)):
        return False  # some tests did not pass
    text = COUNT.sub(" <count> ", text)
    for pattern, word in PARTS:
        text = pattern.sub(word, text)
    said = [word for word in re.split(r"[\s,;:()]+|\.(?=\s)|'s(?=\s)|(?<=\w)-(?=\w)", text.lower()) if word]
    known = set(said)
    if any(word not in WORDS and word not in names for word in said) or not known & STATE:
        return False
    if said[0] in STATE:
        return False  # "Open PR #12 on Monday" is an order or a plan
    if "review" in known and known & {"pass", "passes", "passed", "finished", "green"}:
        return False  # a review's result can count as an approval
    return bool(known & {"<request>", "<count>"} or known & {"ci", "tests", "checks", "chat"} and known & TODAY or "chat" in known and "<state>" in known)


def wording(fact):
    """Every word and sign in order except articles, and the date: what two facts must share to be the same."""
    words = [word.rstrip(",;:") for word in fact["text"].strip().removesuffix(".").split()]
    words = [word for word in words if word.lower() not in ("a", "an", "the")]
    return " ".join(words[:1]).lower(), *words[1:], fact["occurred_at"], fact["project_id"]


def plan(database, managers=()):
    """[{id, kind, old, new, old_topic, new_topic, same_as}] for the current facts, newest first; `new` is None for a fact to hide."""
    texts = {row["id"]: row["text"] for row in database.execute("SELECT id, text FROM sources WHERE scope_id = ?", (DEFAULT_SCOPE,))}
    who = {source_id: speakers(text, None, managers) for source_id, text in texts.items()}
    own = f"f.scope_id = ? AND f.kind NOT IN ('problem', 'fix')"
    stated = defaultdict(set)  # also what stated an older copy of the same words
    for text, source_id in database.execute(f"SELECT f.text, s.source_id FROM facts f JOIN fact_sources s ON s.fact_id = f.id WHERE {own}", (DEFAULT_SCOPE,)):
        stated[text.lower()].add(source_id)
    stored = set(stated) | {row[0].lower() for row in database.execute("SELECT text FROM facts")}
    changes, seen = [], {}
    for fact in database.execute(f"SELECT f.* FROM facts f WHERE {own} AND {CURRENT} ORDER BY f.recorded_at DESC, f.id", (DEFAULT_SCOPE,)).fetchall():
        text, topic, sources = fact["text"], fact["topic"], stated[fact["text"].lower()]
        change = {"id": fact["id"], "kind": None, "old": text, "new": None, "old_topic": topic, "new_topic": topic, "same_as": None, "sources": sorted(sources)}
        known = bool(sources) and all(source_id in texts for source_id in sources)
        # A note, an unclear text or a correction has no certain speaker and counts as the owner's.
        never_the_owner = known and all(who[source_id] and OWNER not in who[source_id] for source_id in sources)
        informed = INFORMED.match(text)
        if known and all(NAMING.match(texts[source_id]) for source_id in sources):
            change["kind"] = "naming"
        elif wording(fact) in seen:
            change.update(kind="repeat", same_as=seen[wording(fact)])
        elif never_the_owner and is_progress(text, topic):
            change["kind"] = "progress"
        elif never_the_owner and is_will(text):
            new = credited([{"text": text, "topic": topic}], texts[min(sources)], None, managers)[0]
            if len({tuple(sorted(set(who[source_id]))) for source_id in sources}) == 1 and new["text"] != text:
                change.update(kind="credit", new=new["text"], new_topic=new["topic"])
        elif never_the_owner and informed and (not informed["day"] or fact["occurred_at"]):  # else the only date would be lost
            new = text[informed.end():]
            new = new[0].upper() + new[1:]
            if not is_will(new) and len(new.split()) > 2:
                change.update(kind="informed", new=new)
        if change["new"] and change["new"].lower() in stored:
            change["kind"] = None  # two facts would become one
        if change["kind"]:
            changes.append(change)
            stored |= {change["new"].lower()} if change["new"] else set()
        if change["kind"] not in ("naming", "progress"):
            seen.setdefault(wording(fact), fact["id"])
    return changes


def reindex(memory, database, fact_ids):
    """Their words are other ones now: drop them from both indexes, so that they are added again."""
    changed = set(fact_ids)
    database.executemany("DELETE FROM facts_fts WHERE rowid = ?", [(row[0],) for row in database.execute("SELECT rowid, fact_id FROM facts_fts") if row[1] in changed])
    database.executemany("DELETE FROM fact_vectors WHERE fact_id = ?", [(fact_id,) for fact_id in changed])
    memory._vector_version = next(memory._versions)
    memory._sync_index(database)


def apply(memory, changes, kinds):
    """Make the planned changes of these kinds, all or none. Returns the run and how many facts of each kind changed.
    A fact that is no longer current, or not as planned, stays as it is."""
    if set(kinds) - set(KINDS):
        raise ValueError("unknown kind")
    run, now, done = uuid.uuid4().hex[:12], timestamp(), Counter()
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        for change in changes:
            if change["kind"] not in kinds:
                continue
            fact = database.execute(f"SELECT f.text, f.topic FROM facts f WHERE f.id = ? AND f.scope_id = ? AND f.kind NOT IN ('problem', 'fix') AND {CURRENT}", (change["id"], DEFAULT_SCOPE)).fetchone()
            now_stated = {row[0] for row in database.execute("SELECT s.source_id FROM facts f JOIN fact_sources s ON s.fact_id = f.id WHERE f.scope_id = ? AND f.text = ? COLLATE NOCASE",
                                                             (DEFAULT_SCOPE, change["old"]))}
            if not fact or (fact["text"], fact["topic"]) != (change["old"], change["old_topic"]) or now_stated - set(change["sources"]):
                done["left alone"] += 1  # another text says it by now, perhaps the owner's
                continue
            if change["new"] is None:
                if change["same_as"] and not database.execute(f"SELECT 1 FROM facts f WHERE f.id = ? AND {CURRENT}", (change["same_as"],)).fetchone():
                    done["left alone"] += 1
                    continue
                database.execute("INSERT INTO hidden_facts VALUES (?, ?, ?, ?, ?)", (change["id"], run, change["kind"], change["same_as"], now))
            else:
                if database.execute("SELECT 1 FROM facts WHERE scope_id = ? AND text = ? COLLATE NOCASE", (DEFAULT_SCOPE, change["new"])).fetchone():
                    done["left alone"] += 1
                    continue
                database.execute("INSERT INTO reworded_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (change["id"], run, change["kind"], change["old"], change["new"], change["old_topic"], change["new_topic"], now))
                database.execute("UPDATE facts SET text = ?, topic = ? WHERE id = ?", (change["new"], change["new_topic"], change["id"]))
            done[change["kind"]] += 1
        reindex(memory, database, [change["id"] for change in changes if change["kind"] in kinds])
    return run, dict(done)


def undo(memory, run):
    """Take back a whole run. Returns how many facts were restored. What has changed since then by other means stays changed."""
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        reworded = database.execute("SELECT * FROM reworded_facts WHERE run = ?", (run,)).fetchall()
        hidden = [row[0] for row in database.execute("SELECT fact_id FROM hidden_facts WHERE run = ?", (run,))]
        if not reworded and not hidden:
            raise ValueError("unknown run, or already undone")
        for row in reworded:
            database.execute("UPDATE facts SET text = ? WHERE id = ? AND text = ?", (row["old_text"], row["fact_id"], row["new_text"]))
            database.execute("UPDATE facts SET topic = ? WHERE id = ? AND topic IS ?", (row["old_topic"], row["fact_id"], row["new_topic"]))
        database.execute("DELETE FROM reworded_facts WHERE run = ?", (run,))
        database.execute("DELETE FROM hidden_facts WHERE run = ?", (run,))
        reindex(memory, database, [row["fact_id"] for row in reworded])
    return len(reworded) + len(hidden)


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


def try_on_copy(path, changes, kinds):
    """Apply and undo on a copy of the database. Returns what was done and the tables that differ afterwards (none, when all is well)."""
    with copied(path) as memory:
        with memory.connect() as database:
            before = contents(database)
        run, done = apply(memory, changes, kinds)
        with memory.connect() as database:
            during = contents(database)
            waiting = database.execute("SELECT COUNT(*) FROM entities WHERE dirty = 1").fetchone()[0]
        restored = undo(memory, run)
        with memory.connect() as database:
            after = contents(database)
    return {"done": done, "current before": len(before["current"]), "current during": len(during["current"]), "summaries to write again": waiting, "restored": restored,
            "same facts stored during": len(before["facts"]) == len(during["facts"]), "different afterwards": [table for table in before if before[table] != after[table]]}


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("plan", "try", "apply", "undo", "runs"))
    parser.add_argument("database", type=Path)
    parser.add_argument("what", nargs="?", help="the plan's file, or the run to undo")
    parser.add_argument("--kinds", default=",".join(KINDS), help="only these, such as credit,informed")
    args = parser.parse_args(arguments)
    if not args.database.is_file():
        parser.error("no such database")
    if args.action != "runs" and not args.what:
        parser.error("name the plan's file or the run")
    if args.action == "plan":
        with copied(args.database) as memory, memory.connect() as database:
            changes = plan(database, tuple(filter(None, map(str.strip, os.environ.get("ARCHIVUM_MANAGERS", "").split(",")))))
        with os.fdopen(os.open(args.what, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            json.dump(changes, file, ensure_ascii=False)
        found = Counter(change["kind"] for change in changes)
        print("\n".join(f"{found[kind]:6} {kind}: {meaning}" for kind, meaning in KINDS.items()))
        return
    if args.action == "runs":
        with Memory(args.database).connect() as database:
            for row in database.execute("SELECT run, kind, COUNT(*) FROM (SELECT run, kind FROM reworded_facts UNION ALL SELECT run, kind FROM hidden_facts) GROUP BY run, kind"):
                print(*row)
        return
    if args.action == "undo":
        print(f"{undo(Memory(args.database), args.what)} facts restored")
        return
    changes, kinds = json.loads(Path(args.what).read_text()), [kind for kind in args.kinds.split(",") if kind]
    if args.action == "try":
        print(json.dumps(try_on_copy(args.database, changes, kinds), indent=1))
        return
    run, done = apply(Memory(args.database), changes, kinds)
    print(f"run {run}: {done}")


if __name__ == "__main__":
    main()
