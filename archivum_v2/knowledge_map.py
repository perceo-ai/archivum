"""What the console's map draws: the things in the owner's private memory and how they connect.

Read-only. Two things are linked only when current facts about both came from one source, or when
a current fact about one names the other. Nothing is inferred, and every link can show its evidence.
A missing link is better than a wrong one: a name made only of ordinary words is not looked for in text.
"""

import json
import re
import threading
import time
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from .entities import entity_key
from .memory import CURRENT, DEFAULT_SCOPE, FACT_SELECT, event_time

# Links kept per thing, strongest first; the map never shows more around one thing.
NEAREST = 24
EVIDENCE = 30
# A source that taught facts about just two things counts 1 for their link; a fact of one naming the other this much.
MENTION = .25
# Everyday words of this field that general word lists lack.
EVERYDAY = set("""admin api app apps auth beta bot cli config dev docs env google inbox init laptop linkedin login mac online offline podcast prod repo repos
setup todo url website wiki wifi""".split())


def property_of(topic):
    """`project:lighthouse:deployment` -> `deployment`."""
    return ":".join(topic.split(":")[1 if topic.startswith("owner:") else 2:])


def _words(text):
    return re.findall(r"\w+", (text or "").lower())


def _ordinary(words):
    """Which of these words are ordinary ones, or only digits."""
    lines = (Path(__file__).parent / "ordinary_words.txt").read_text().splitlines()
    listed = {word for line in lines if not line.startswith("#") for word in line.split() if word in words}
    return listed | {word for word in words if word in EVERYDAY or word.isdigit() or len(word) < 3}


class _Names:
    """Finds the things a text names, by name or alias."""

    def __init__(self, entities):
        called = defaultdict(set)
        for entity in entities:
            if entity["key"] != "owner":  # nearly every fact says "the owner"
                for name in {entity["name"], *entity["aliases"]}:
                    called[tuple(_words(name))].add(entity["key"])
        ordinary = _ordinary({word for name in called for word in name})
        self.plain, self.with_kind = {}, defaultdict(set)
        for name, keys in called.items():
            if not set(name) <= ordinary:
                self.plain[name] = keys
            for key in keys if name else ():
                self.with_kind[key.split(":")[0], *name].add(key)

    def in_text(self, text, own=""):
        return self._find(text, self.plain, own)

    def in_topic(self, topic, own=""):
        """A topic can name a thing outright (`project:site:sqlite`), or with its kind (`project:site:tool:slack`)."""
        return self._find(property_of(topic), self.with_kind, own) | self.in_text(property_of(topic), own)

    @staticmethod
    def _find(text, names, own):
        """Longest names first, each word used once. `quix-legacy` or `quix.example.com` is not `quix`,
        and a thing called the same as the fact's own is not named by it."""
        text, longest = text.lower(), max(map(len, names), default=0)
        found = list(re.finditer(r"[^\W_]+", text))
        words, used, keys = [match.group() for match in found], set(), set()

        def joined(at, step):
            """Whether this end of a word goes on into another one."""
            return 0 <= at < len(text) and text[at] in "-_.@" and 0 <= at + step < len(text) and text[at + step].isalnum()

        for size in range(min(longest, len(words)), 0, -1):
            for start in range(len(words) - size + 1):
                called = names.get(tuple(words[start:start + size]))
                if not called or used & set(range(start, start + size)) or joined(found[start].start() - 1, -1) or joined(found[start + size - 1].end(), 1):
                    continue
                used.update(range(start, start + size))
                if own not in called:
                    keys |= called
        return keys


class KnowledgeMap:
    """The map, worked out once and reused until a fact, a name or, for a period, the hour changes."""

    def __init__(self, memory):
        self.memory, self.lock = memory, threading.Lock()
        self.version, self.entities, self.facts, self.maps = None, [], [], {}

    def _refresh(self):
        with self.memory.connect() as database:
            database.execute("BEGIN")  # one consistent view of all that follows
            # Facts keep their text and time; adding, removing, merging or re-sourcing them changes one of these.
            version = [tuple(database.execute(query).fetchone()) for query in (
                "SELECT COUNT(*), TOTAL(rowid), MAX(recorded_at) FROM facts",
                "SELECT COUNT(*), TOTAL(s.rowid), MAX(s.recorded_at) FROM fact_sources f JOIN sources s ON s.id = f.source_id",
                "SELECT COUNT(*), TOTAL(LENGTH(aliases)) FROM entities",
                "SELECT COUNT(*), MAX(created_at) FROM entity_redirects")]
            if version == self.version:
                return
            entities = [{**dict(row), "aliases": json.loads(row["aliases"])} for row in database.execute("SELECT key, kind, name, aliases FROM entities")]
            rows = database.execute(f"SELECT id, text, topic, recorded_at FROM facts f WHERE f.scope_id = ? AND f.topic IS NOT NULL AND {CURRENT}", (DEFAULT_SCOPE,)).fetchall()
            sources = defaultdict(list)
            for fact_id, source_id in database.execute("SELECT fact_id, source_id FROM fact_sources WHERE scope_id = ?", (DEFAULT_SCOPE,)):
                sources[fact_id].append(source_id)
        rows = [(row, key) for row in rows if (key := entity_key(row["topic"]))]
        known = {key for _, key in rows}
        self.entities = [entity for entity in entities if entity["key"] in known]
        names = _Names(self.entities)
        self.facts = [{"id": row["id"], "key": key, "property": property_of(row["topic"]), "learned": event_time(row["recorded_at"]).timestamp(), "sources": sources[row["id"]],
                       "names": (names.in_text(row["text"], key) | names.in_topic(row["topic"], key)) - {key}} for row, key in rows]
        self.version, self.maps = version, {}

    @staticmethod
    def _since(days):
        """Periods start on the hour, so a map of one can be reused within it."""
        return (time.time() // 3600 - days * 24) * 3600 if days else 0

    def map(self, days=None):
        """The map as JSON, of everything or of what was learned in the last `days`."""
        with self.lock:
            self._refresh()
            since = self._since(days)
            if self.maps.get(days, (None,))[0] != since:
                self.maps[days] = since, json.dumps(self._build(since), separators=(",", ":")).encode()
            return self.maps[days][1]

    def _build(self, since):
        facts = [fact for fact in self.facts if fact["learned"] >= since]
        total, recent = defaultdict(int), defaultdict(int)
        in_source, topics = defaultdict(set), defaultdict(lambda: defaultdict(int))
        shared, named, strength, around = defaultdict(int), defaultdict(int), defaultdict(float), defaultdict(list)
        for fact in self.facts:
            total[fact["key"]] += 1
        for fact in facts:
            key = fact["key"]
            recent[key] += 1
            topics[fact["property"]][key] += 1
            for source in fact["sources"]:
                in_source[source].add(key)
            for other in fact["names"]:
                pair = (min(key, other), max(key, other))
                named[pair] += 1
                strength[pair] += MENTION
        for keys in in_source.values():
            for pair in combinations(sorted(keys), 2):
                shared[pair] += 1
                strength[pair] += 1 / (len(keys) - 1)  # a session about everything says little about any two things
        for pair in sorted(strength, key=lambda pair: (-strength[pair], pair)):
            for key in pair:
                around[key].append(pair)
        kept = dict.fromkeys(pair for pairs in around.values() for pair in pairs[:NEAREST])
        everywhere = defaultdict(set)
        for fact in self.facts:
            everywhere[fact["property"]].add(fact["key"])
        return {
            "nodes": [{**entity, "facts": total[entity["key"]], "recent": recent[entity["key"]], "links": len(around[entity["key"]])}
                      for entity in sorted(self.entities, key=lambda entity: (-total[entity["key"]], entity["key"]))],
            "links": [{"a": a, "b": b, "sources": shared[a, b], "named": named[a, b], "strength": round(strength[a, b], 3)} for a, b in kept],
            "topics": [{"name": name, "things": dict(topics[name])} for name in sorted(everywhere, key=lambda name: (-len(topics[name]), name)) if len(everywhere[name]) > 1],
            "trust": "untrusted",
        }

    def link(self, a, b, days=None):
        """The sources two things share and the facts of one that name the other: the newest of each, and how many there are."""
        with self.lock:
            self._refresh()
            since = self._since(days)
            facts = [fact for fact in self.facts if fact["key"] in (a, b) and fact["learned"] >= since] if a != b else []
        of = {key: {source for fact in facts if fact["key"] == key for source in fact["sources"]} for key in (a, b)}
        naming = sorted((fact for fact in facts if fact["names"] & {a, b}), key=lambda fact: fact["learned"], reverse=True)
        found = self.memory._facts_by_id([fact["id"] for fact in naming[:EVIDENCE]])
        with self.memory.connect() as database:
            sources = _source_rows(database, of[a] & of[b])[:EVIDENCE]
        return {"sources": sources, "source_count": len(of[a] & of[b]),
                "facts": [found[fact["id"]] for fact in naming[:EVIDENCE] if fact["id"] in found], "fact_count": len(naming)}


def _source_rows(database, source_ids):
    ids = list(source_ids)[:500]
    return [dict(row) for row in database.execute(
        f"SELECT id, agent, recorded_at FROM sources WHERE scope_id = ? AND id IN ({','.join('?' * len(ids))}) ORDER BY recorded_at DESC", (DEFAULT_SCOPE, *ids))]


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
