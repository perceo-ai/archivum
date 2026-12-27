"""Invented memory for trying the console: no real person, project or machine is described here."""
import random
from datetime import datetime, timedelta, timezone

PROJECTS = ["lighthouse", "tidepool", "paper-kite", "orchard", "moonbase", "field-notes", "slow-radio", "harbor-map", "copper-kettle", "night-train"]
PEOPLE = ["ada-example", "bram-sample", "cleo-test", "dov-placeholder", "esme-fixture", "farid-mock", "greta-stub", "hugo-demo"]
TOOLS = ["sqlite", "ripgrep", "playwright", "ffmpeg", "tailwind", "pytest", "obsidian", "figma", "terraform", "duckdb"]
MACHINES = ["walnut", "basalt", "juniper", "marlin"]
SERVICES = ["example-dns", "example-mail", "example-ci", "example-storage"]
ORGS = ["example-labs", "sample-school"]
PROPERTIES = ["status", "deployment", "decision", "testing", "design", "owner", "schedule", "problem", "next-step", "storage", "release", "budget"]
STATEMENTS = [
    "{name} moved its {prop} work to {other} after the old setup kept failing",
    "{name} uses {other} for {prop}",
    "The {prop} of {name} was reviewed and approved",
    "{name} should keep its {prop} simple until the first release",
    "The owner decided that {name} handles {prop} before {other} does",
    "{name} has an open question about {prop}",
]
START = datetime.now(timezone.utc) - timedelta(days=355)


def spaced(key):
    return key.split(":", 1)[-1].replace("-", " ")


def fill(memory, facts=4250, extra_entities=140, seed=7, summaries=True):
    """Add about `facts` current facts over entities whose sizes fall off like real ones do."""
    pick = random.Random(seed)
    keys = [f"{kind}:{name}" for kind, names in (("project", PROJECTS), ("person", PEOPLE), ("tool", TOOLS), ("machine", MACHINES),
                                               ("service", SERVICES), ("org", ORGS)) for name in names]
    pick.shuffle(keys)
    keys += [f"{pick.choice(['project', 'tool', 'service', 'person'])}:sample-{number}" for number in range(extra_entities)]
    weights = [1 / (rank + 1) ** 0.85 for rank in range(len(keys))]
    made, number, previous = 0, 0, None
    while made < facts:
        size = min(pick.randint(20, 60), facts - made)
        cast = pick.choices(keys, weights, k=3)
        when = START + timedelta(days=350 * made / facts)
        batch = []
        for index in range(size):
            key, other = pick.choice(cast), pick.choice(cast)
            prop = pick.choice(PROPERTIES)
            if index % 9 == 0:
                batch.append({"text": f"The owner prefers {prop} notes that are short, example {number}-{index}", "topic": f"owner:{prop}", "occurred_at": when.date().isoformat()})
            else:
                text = pick.choice(STATEMENTS).format(name=spaced(key), other=spaced(other), prop=prop)
                batch.append({"text": f"{text} (note {number}-{index})", "topic": f"{key}:{prop}",
                              "occurred_at": when.date().isoformat() if index % 7 else None})
        source = memory.capture(pick.choice(["claude", "codex", "ingest:notes"]), f"synthetic/{number}", f"Synthetic session {number}.\n" + "\n".join(fact["text"] for fact in batch))
        memory.apply(source, batch)
        made, number = made + size, number + 1
        if previous and number % 6 == 0:  # some facts are corrected later, so there is a past to show
            memory.correct(previous, f"Updated: {memory.current_fact(previous)['text']}")
        previous = memory.recall(limit=1)[0]["id"]
    if summaries:
        for entity in memory.entities():
            used = memory.facts_for_entity(entity["key"])[:5]
            memory.store_summary(entity["key"], f"{spaced(entity['key']).capitalize()} is an invented {entity['kind']} used to try the console. "
                                 f"Recent notes cover {', '.join(sorted({fact['topic'].split(':')[-1] for fact in used}))}.", [fact["id"] for fact in used])
        with memory.connect() as database:
            database.execute("UPDATE entities SET dirty = 0")  # as after the worker wrote them
    # Spread the learned dates over the year, as they would be after a year of use.
    with memory.connect() as database:
        rows = database.execute("SELECT id FROM facts ORDER BY recorded_at, rowid").fetchall()
        for position, row in enumerate(rows):
            learned = START + timedelta(days=355 * position / len(rows))
            database.execute("UPDATE facts SET recorded_at = ? WHERE id = ?", (learned.isoformat(), row["id"]))
