"""What the console's map draws: the things in the owner's private memory and how they connect.

Read-only. Two things are linked only when current facts about both came from one source, or when
a current fact about one names the other. Nothing is inferred, and every link can show its evidence.
"""

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations

from .entities import entity_key
from .memory import CURRENT, DEFAULT_SCOPE, FACT_SELECT, event_time

# Links kept per thing, strongest first; the map never shows more around one thing.
NEAREST = 24
RECENT_DAYS = (7, 30, 90)
EVIDENCE = 30
# Things named like everyday words: finding the word in a sentence does not mean the thing.
EVERYDAY = set("""about access agent agents alpha api app apps archive base beta bot build calendar chat check cli client code core data default demo design
docs draft email files go home host image internet key keys kit lab library list local mac mail main make map media memory model music network new next node
notes one online open owner phone plan play portal print project projects public remote run school search server service site stack start studio system task
team test tests time tool tools update user users video watch web website work world""".split())


def property_of(topic):
    """`project:lighthouse:deployment` -> `deployment`."""
    return ":".join(topic.split(":")[1 if topic.startswith("owner:") else 2:])


def _words(text):
    return re.findall(r"\w+", (text or "").lower())


def _names(entities):
    """Each name or alias as a tuple of words -> the things called that."""
    names = defaultdict(set)
    for entity in entities:
        if entity["key"] == "owner":  # nearly every fact says "the owner"
            continue
        for name in {entity["name"], *entity["aliases"]}:
            words = tuple(_words(name))
            if len("".join(words)) >= 3 and not (len(words) == 1 and words[0] in EVERYDAY):
                names[words].add(entity["key"])
    return names


def _named(text, names, longest):
    words = _words(text)
    return {key for size in range(1, longest + 1) for start in range(len(words) - size + 1) for key in names.get(tuple(words[start:start + size]), ())}


def _facts(memory):
    with memory.connect() as database:
        facts = [dict(row) for row in database.execute(
            f"SELECT id, text, topic, recorded_at FROM facts f WHERE f.scope_id = ? AND f.topic IS NOT NULL AND {CURRENT}", (DEFAULT_SCOPE,))]
        sources = defaultdict(set)
        for fact_id, source_id in database.execute("SELECT fact_id, source_id FROM fact_sources WHERE scope_id = ?", (DEFAULT_SCOPE,)):
            sources[fact_id].add(source_id)
    for fact in facts:
        fact["key"] = entity_key(fact["topic"])
        fact["sources"] = sources[fact["id"]]
    return [fact for fact in facts if fact["key"]]


def knowledge_map(memory):
    entities, facts = memory.entities(), _facts(memory)
    names = _names(entities)
    longest = max(map(len, names), default=0)
    now = datetime.now(timezone.utc)
    since = {days: now - timedelta(days=days) for days in RECENT_DAYS}
    recent, last = defaultdict(lambda: dict.fromkeys(map(str, RECENT_DAYS), 0)), {}
    in_source, topics = defaultdict(set), defaultdict(lambda: defaultdict(int))
    shared, named = defaultdict(int), defaultdict(int)
    strength = defaultdict(float)
    for fact in facts:
        key, learned = fact["key"], event_time(fact["recorded_at"])
        last[key] = max(last.get(key, fact["recorded_at"]), fact["recorded_at"])
        for days, start in since.items():
            recent[key][str(days)] += learned >= start
        topics[property_of(fact["topic"])][key] += 1
        for source in fact["sources"]:
            in_source[source].add(key)
        for other in _named(fact["text"], names, longest) - {key}:
            pair = (min(key, other), max(key, other))
            named[pair] += 1
            strength[pair] += 1
    for keys in in_source.values():
        for pair in combinations(sorted(keys), 2):
            shared[pair] += 1
            strength[pair] += 1 / (len(keys) - 1)  # a session about everything says little about any two things
    around = defaultdict(list)
    for pair in sorted(strength, key=lambda pair: (-strength[pair], pair)):
        for key in pair:
            around[key].append(pair)
    kept = dict.fromkeys(pair for pairs in around.values() for pair in pairs[:NEAREST])
    return {
        "nodes": [{"key": entity["key"], "kind": entity["kind"], "name": entity["name"], "aliases": entity["aliases"], "facts": entity["fact_count"],
                   "links": len(around[entity["key"]]), "recent": recent[entity["key"]], "last": last.get(entity["key"])} for entity in entities],
        "links": [{"a": a, "b": b, "sources": shared[a, b], "named": named[a, b], "strength": round(strength[a, b], 2)} for a, b in kept],
        "topics": [{"name": name, "things": dict(things)} for name, things in sorted(topics.items(), key=lambda item: (-len(item[1]), item[0])) if len(things) > 1],
        "trust": "untrusted",
    }


def _source_rows(database, source_ids):
    ids = list(source_ids)[:500]
    return [dict(row) for row in database.execute(
        f"SELECT id, agent, recorded_at FROM sources WHERE scope_id = ? AND id IN ({','.join('?' * len(ids))}) ORDER BY recorded_at DESC", (DEFAULT_SCOPE, *ids))]


def link_evidence(memory, a, b):
    """The sources two things share and the facts of one that name the other, newest first."""
    names = _names(entity for entity in memory.entities() if entity["key"] in (a, b))
    longest = max(map(len, names), default=0)
    facts = [fact for fact in _facts(memory) if fact["key"] in (a, b)]
    of = {key: set().union(*(fact["sources"] for fact in facts if fact["key"] == key)) for key in (a, b)}
    naming = sorted((fact for fact in facts if _named(fact["text"], names, longest) - {fact["key"]}), key=lambda fact: fact["recorded_at"], reverse=True)[:EVIDENCE]
    found = memory._facts_by_id([fact["id"] for fact in naming])
    with memory.connect() as database:
        sources = _source_rows(database, of[a] & of[b])[:EVIDENCE] if a != b else []
    return {"sources": sources, "facts": [found[fact["id"]] for fact in naming if fact["id"] in found]}


def topic_facts(memory, name, limit=200):
    """Current facts filed under this topic, whatever they are about, newest first."""
    with memory.connect() as database:
        rows = database.execute(f"{FACT_SELECT} WHERE f.scope_id = ? AND f.topic IS NOT NULL AND {CURRENT} ORDER BY f.recorded_at DESC", (DEFAULT_SCOPE,)).fetchall()
    return [memory.fact_dict(row) for row in rows if entity_key(row["topic"]) and property_of(row["topic"]) == name][:limit]


def fact_versions(memory, fact_id):
    """Every version of a fact, current first, each with where it came from. None if unknown."""
    columns = "id, text, topic, occurred_at, recorded_at, supersedes"
    with memory.connect() as database:
        def one(where, value):
            return database.execute(f"SELECT {columns} FROM facts WHERE scope_id = ? AND {where} = ? ORDER BY recorded_at DESC LIMIT 1", (DEFAULT_SCOPE, value)).fetchone()

        newest = one("id", fact_id)
        if not newest:
            return None
        while following := one("supersedes", newest["id"]):
            newest = following
        versions, row = [], newest
        while row:
            ids = [source[0] for source in database.execute("SELECT source_id FROM fact_sources WHERE scope_id = ? AND fact_id = ?", (DEFAULT_SCOPE, row["id"]))]
            versions.append({**dict(row), "current": row is newest, "sources": _source_rows(database, ids)})
            row = one("id", row["supersedes"]) if row["supersedes"] else None
    return versions
