import hashlib
import json
import os
import re
import secrets
import sqlite3
import itertools
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .entities import entity_key, entity_matches, named_in, normalize_name
from .redaction import redact
from .search import VectorIndex, normalized, rrf
from .topics import normalize_topic


MAX_RETRY_SECONDS = 3600
# Candidates taken from each ranking before fusion; a window or entity filter looks deeper.
CANDIDATES = 50
FILTERED_CANDIDATES = 500
QUERY_EMBED_TIMEOUT = 1.0
RECALL_MODES = {"auto", "keyword", "hybrid"}
FTS_SCHEMA = "CREATE VIRTUAL TABLE facts_fts USING fts5(fact_id UNINDEXED, text, topic, tokenize='porter unicode61')"


class SourceConflict(ValueError):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def event_time(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("occurred_at must be an ISO date or timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("occurred_at must be an ISO date or timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


CURRENT = "NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id)"
FACT_SELECT = (
    "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE fact_id = f.id) AS source_ids "
    "FROM facts f JOIN sources s ON s.id = f.source_id "
)


def match_expression(query):
    """An FTS5 query matching any of the query's words, safe for any input."""
    terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)[:24]
    return " OR ".join(f'"{term}"' for term in dict.fromkeys(terms))


class Memory:
    def __init__(self, path):
        self.path = Path(path)
        self.embedder, self.vectors = None, VectorIndex()
        self._versions = itertools.count(1)  # next() is atomic, unlike += from several threads
        self._vector_version = 0
        self._local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                    text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                    processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                    UNIQUE(agent, external_id)
                );
                CREATE TABLE IF NOT EXISTS facts (
                    id TEXT PRIMARY KEY, text TEXT NOT NULL, occurred_at TEXT,
                    recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                    supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT
                );
                CREATE INDEX IF NOT EXISTS facts_supersedes ON facts(supersedes);
                CREATE INDEX IF NOT EXISTS facts_source ON facts(source_id);
                CREATE TABLE IF NOT EXISTS fact_sources (
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    PRIMARY KEY (fact_id, source_id)
                );
                CREATE TABLE IF NOT EXISTS clients (
                    id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT
                );
            """)
            if "topic" not in {row["name"] for row in database.execute("PRAGMA table_info(facts)")}:
                database.execute("ALTER TABLE facts ADD COLUMN topic TEXT")
            source_columns = {row["name"] for row in database.execute("PRAGMA table_info(sources)")}
            for name, kind in (("processed", "INTEGER NOT NULL DEFAULT 0"), ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("retry_at", "TEXT")):
                if name not in source_columns:
                    database.execute(f"ALTER TABLE sources ADD COLUMN {name} {kind}")
            database.execute("INSERT OR IGNORE INTO fact_sources SELECT id, source_id FROM facts")
            database.executescript("""
                CREATE TABLE IF NOT EXISTS entities (
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
                    summary TEXT, summary_fact_ids TEXT, summarized_at TEXT,
                    dirty INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT
                );
                CREATE TABLE IF NOT EXISTS entity_redirects (from_key TEXT PRIMARY KEY, to_key TEXT NOT NULL, created_at TEXT NOT NULL);
            """)
            self._ensure_entities(database, [row[0] for row in database.execute("SELECT DISTINCT topic FROM facts WHERE topic IS NOT NULL")])
            database.execute("CREATE TABLE IF NOT EXISTS fact_vectors (fact_id TEXT PRIMARY KEY, model TEXT NOT NULL, vector BLOB NOT NULL)")
            existing = database.execute("SELECT sql FROM sqlite_master WHERE name = 'facts_fts'").fetchone()
            if existing and existing[0] != FTS_SCHEMA:
                database.execute("DROP TABLE facts_fts")  # an older tokenizer; rebuilt below
                existing = None
            if not existing:
                database.execute(FTS_SCHEMA)
            self._sync_index(database)
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys = ON")
        try:
            yield database
            database.commit()
        except Exception:
            database.rollback()
            raise
        finally:
            database.close()

    def capture(self, agent, external_id, text):
        if not all(isinstance(value, str) and value.strip() for value in (agent, external_id, text)):
            raise ValueError("agent, external_id and text are required")
        text = redact(text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            existing = database.execute(
                "SELECT id, digest FROM sources WHERE agent = ? AND external_id = ?",
                (agent, external_id),
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise SourceConflict("source id already has different content")
                return existing["id"]
            source_id = uuid.uuid4().hex
            database.execute(
                "INSERT INTO sources(id, agent, external_id, text, digest, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (source_id, agent, external_id, text, digest, timestamp()),
            )
            return source_id

    def issue_client(self, label, role, bootstrap=False):
        if not isinstance(label, str) or not label.strip() or len(label) > 100 or role not in ("owner", "agent"):
            raise ValueError("valid label and role are required")
        token = "av2_" + secrets.token_urlsafe(32)
        client_id = uuid.uuid4().hex
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if bootstrap and database.execute("SELECT 1 FROM clients WHERE role = 'owner' AND revoked_at IS NULL").fetchone():
                raise ValueError("an active owner already exists")
            database.execute("INSERT INTO clients VALUES (?, ?, ?, ?, ?, NULL)",
                             (client_id, label.strip(), role, hashlib.sha256(token.encode()).hexdigest(), timestamp()))
        return {"id": client_id, "label": label.strip(), "role": role, "token": token}

    def authenticate(self, token):
        with self.connect() as database:
            row = database.execute("SELECT id, label, role FROM clients WHERE token_hash = ? AND revoked_at IS NULL",
                                   (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
            return dict(row) if row else None

    def clients(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT id, label, role, created_at, revoked_at FROM clients ORDER BY created_at")]

    def revoke_client(self, client_id):
        with self.connect() as database:
            return database.execute("UPDATE clients SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (timestamp(), client_id)).rowcount > 0

    def pending(self, due_only=False):
        """Unfinished sources; `due_only` leaves out those still waiting to be retried."""
        with self.connect() as database:
            rows = [dict(row) for row in database.execute("SELECT * FROM sources WHERE status != 'done' ORDER BY recorded_at")]
        now = timestamp()
        return [row for row in rows if not due_only or not row["retry_at"] or row["retry_at"] <= now]

    def source_status(self, source_id):
        with self.connect() as database:
            row = database.execute("SELECT status FROM sources WHERE id = ?", (source_id,)).fetchone()
            return row["status"] if row else None

    def source(self, source_id):
        with self.connect() as database:
            row = database.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        return dict(row) if row else None

    def sources(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM sources ORDER BY recorded_at DESC")]

    def failure(self, source_id, error, back_off=True):
        """Record a failure. The first retry is immediate; later ones wait 1, 2, 4... minutes, up to an hour.

        With `back_off` false (the provider is down, which is not the source's fault) the wait does not grow.
        """
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT attempts FROM sources WHERE id = ? AND status != 'done'", (source_id,)).fetchone()
            if row is None:
                return
            attempts, retry_at = row["attempts"], None
            if back_off:
                attempts += 1
                if attempts > 1:
                    wait = min(60 * 2 ** min(attempts - 2, 10), MAX_RETRY_SECONDS)
                    retry_at = (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat()
            database.execute("UPDATE sources SET status = 'failed', error = ?, attempts = ?, retry_at = ? WHERE id = ?",
                             (str(error)[:500], attempts, retry_at, source_id))

    def apply(self, source_id, facts, processed=None):
        """Store facts for a source and finish it.

        `processed` says how many characters of its text have been extracted so far; until that
        covers the whole text the source stays pending and resumes from there.
        """
        if not isinstance(facts, list):
            raise ValueError("facts must be a list")
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get("text"), str) or not fact["text"].strip():
                raise ValueError("each fact needs nonempty text")
            event_time(fact.get("occurred_at"))
            if fact.get("supersedes") is not None and not isinstance(fact["supersedes"], str):
                raise ValueError("supersedes must be a fact id")
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            source = database.execute("SELECT status, text FROM sources WHERE id = ?", (source_id,)).fetchone()
            if source is None:
                raise ValueError("unknown source")
            if source["status"] == "done":
                return
            for fact in facts:
                content = redact(fact["text"].strip())
                existing = database.execute(
                    "SELECT id, occurred_at, topic FROM facts f WHERE f.text = ? COLLATE NOCASE AND NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id)",
                    (content,),
                ).fetchone()
                new_time = event_time(fact.get("occurred_at"))
                if existing:
                    existing_time = event_time(existing["occurred_at"])
                    if not new_time or (existing_time and new_time <= existing_time):
                        database.execute("INSERT OR IGNORE INTO fact_sources VALUES (?, ?)", (existing["id"], source_id))
                        continue
                predecessor_id = fact.get("supersedes")
                predecessor = database.execute(
                    "SELECT * FROM facts f WHERE f.id = ? AND NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id)",
                    (predecessor_id,),
                ).fetchone() if predecessor_id else None
                old_time = event_time(predecessor["occurred_at"]) if predecessor else None
                topic = self._redirect(database, normalize_topic(redact(fact["topic"])) if isinstance(fact.get("topic"), str) else None)
                # Stored keys may predate normalization, so compare normalized forms.
                if not predecessor or not topic or topic != normalize_topic(predecessor["topic"]) or not new_time or not old_time or new_time <= old_time:
                    predecessor_id = None
                if existing and not predecessor_id:
                    # The same statement restated with a newer date replaces the older copy.
                    predecessor_id = existing["id"]
                    topic = topic or existing["topic"]
                fact_id = uuid.uuid4().hex
                database.execute(
                    "INSERT INTO facts(id, text, occurred_at, recorded_at, source_id, supersedes, topic) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (fact_id, content, fact.get("occurred_at"), timestamp(), source_id, predecessor_id, topic),
                )
                database.execute("INSERT INTO fact_sources VALUES (?, ?)", (fact_id, source_id))
            size = len(source["text"])  # not SQL length(), which stops at a NUL character
            self._sync_index(database)
            finished = processed is None or processed >= size
            database.execute("UPDATE sources SET status = ?, error = NULL, processed = ?, attempts = 0, retry_at = NULL WHERE id = ?",
                             ("done" if finished else "pending", size if finished else processed, source_id))

    def history(self):
        with self.connect() as database:
            rows = database.execute(
                "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE fact_id = f.id) AS source_ids "
                "FROM facts f JOIN sources s ON s.id = f.source_id ORDER BY f.recorded_at DESC"
            )
            return [self.fact_dict(row) for row in rows]

    @staticmethod
    def fact_dict(row):
        fact = dict(row)
        fact["source_ids"] = (fact["source_ids"] or "").split(",") if fact["source_ids"] else []
        return fact

    @property
    def last_recall_mode(self):
        """`hybrid` or `keyword`: how this thread's last recall ranked its results."""
        return getattr(self._local, "mode", "keyword")

    @last_recall_mode.setter
    def last_recall_mode(self, value):
        self._local.mode = value

    def attach_embedder(self, embedder):
        """Enable hybrid recall; `embedder.model` names the vectors it produces."""
        self.embedder = embedder

    def facts_without_vectors(self, model, limit):
        with self.connect() as database:
            rows = database.execute(
                f"SELECT id, text, topic FROM facts f WHERE {CURRENT} AND NOT EXISTS "
                "(SELECT 1 FROM fact_vectors v WHERE v.fact_id = f.id AND v.model = ?) ORDER BY f.recorded_at LIMIT ?", (model, limit))
            return [dict(row) for row in rows]

    def store_vectors(self, model, items):
        """Store (fact_id, vector, topic) items. A fact that stopped being current, or whose topic
        changed (a merge) while it was embedded, is skipped and embedded again later."""
        rows = [(fact_id, model, normalized(vector).tobytes(), fact_id, topic) for fact_id, vector, topic in items]
        with self.connect() as database:
            database.executemany(
                "INSERT OR REPLACE INTO fact_vectors(fact_id, model, vector) SELECT ?, ?, ? WHERE EXISTS "
                f"(SELECT 1 FROM facts f WHERE f.id = ? AND f.topic IS ? AND {CURRENT})", rows)
        self._vector_version = next(self._versions)

    def vector_state(self):
        """Changes whenever the stored vectors for the embedder's model change."""
        model = self.embedder.model if self.embedder else None
        with self.connect() as database:
            count, top = database.execute("SELECT COUNT(*), MAX(rowid) FROM fact_vectors WHERE model = ?", (model,)).fetchone()
        return (count, top, self._vector_version, model)

    def vectors_for(self, model):
        with self.connect() as database:
            return [(row[0], row[1]) for row in database.execute(
                f"SELECT v.fact_id, v.vector FROM fact_vectors v JOIN facts f ON f.id = v.fact_id WHERE v.model = ? AND {CURRENT}", (model,))]

    def _sync_index(self, database):
        """Make the keyword index hold exactly the current facts.

        Comparing id sets after each write covers every way a fact stops or starts being
        current: supersession, correction, and deletion relinking a predecessor.
        """
        current = {row[0]: row for row in database.execute(f"SELECT id, text, topic FROM facts f WHERE {CURRENT}")}
        rows = database.execute("SELECT rowid, fact_id, topic FROM facts_fts").fetchall()
        rowids, indexed = {row[1]: row[0] for row in rows}, {row[1]: row[2] for row in rows}
        removed, added = indexed.keys() - current.keys(), current.keys() - indexed.keys()
        # By rowid: fact_id is UNINDEXED, so deleting by it would scan the whole table each time.
        database.executemany("DELETE FROM facts_fts WHERE rowid = ?", [(rowids[fact_id],) for fact_id in removed])
        database.executemany("INSERT INTO facts_fts(fact_id, text, topic) VALUES (?, ?, ?)", [tuple(current[fact_id]) for fact_id in added])
        # Any fact entering or leaving the current set changes what its entity's summary should say.
        changed = [indexed[fact_id] for fact_id in removed] + [current[fact_id][2] for fact_id in added]
        keys = self._ensure_entities(database, changed)
        database.executemany("UPDATE entities SET dirty = 1 WHERE key = ?", [(key,) for key in keys])
        stale = database.execute(f"DELETE FROM fact_vectors WHERE fact_id NOT IN (SELECT id FROM facts f WHERE {CURRENT})").rowcount
        if stale:
            self._vector_version = next(self._versions)

    def keyword_ranked(self, query, limit=50):
        """Ids of current facts matching any word of the query, best BM25 first."""
        expression = match_expression(query)
        if not expression:
            return []
        with self.connect() as database:
            return [row[0] for row in database.execute(
                "SELECT fact_id FROM facts_fts WHERE facts_fts MATCH ? ORDER BY bm25(facts_fts) LIMIT ?", (expression, limit))]

    def _facts_by_id(self, ids):
        if not ids:
            return {}
        with self.connect() as database:
            rows = database.execute(f"{FACT_SELECT} WHERE f.id IN ({','.join('?' * len(ids))}) AND {CURRENT}", list(ids)).fetchall()
        return {row["id"]: self.fact_dict(row) for row in rows}

    @staticmethod
    def _ensure_entities(database, topics):
        """Create entity rows for these topics' entities; returns their keys."""
        keys = {key for key in map(entity_key, topics) if key}
        for key in keys:
            kind, _, name = key.partition(":")
            name = name or key
            database.execute("INSERT OR IGNORE INTO entities(key, kind, name, aliases) VALUES (?, ?, ?, ?)",
                             (key, kind, name, json.dumps([name])))
        return keys

    @staticmethod
    def _redirect(database, topic):
        """Rewrite a topic whose entity was merged into another."""
        key = entity_key(topic)
        if not key or key == "owner":
            return topic
        row = database.execute("SELECT to_key FROM entity_redirects WHERE from_key = ?", (key,)).fetchone()
        return row[0] + topic[len(key):] if row else topic

    @staticmethod
    def _entity_row(row, fact_count):
        entity = dict(row)
        entity["aliases"] = json.loads(entity["aliases"])
        entity["summary_fact_ids"] = json.loads(entity["summary_fact_ids"]) if entity["summary_fact_ids"] else []
        entity["fact_count"] = fact_count
        return entity

    def _fact_counts(self, database):
        counts = {}
        for (topic,) in database.execute(f"SELECT topic FROM facts f WHERE topic IS NOT NULL AND {CURRENT}"):
            key = entity_key(topic)
            if key:
                counts[key] = counts.get(key, 0) + 1
        return counts

    def entities(self):
        """Entities that have current facts, largest first."""
        with self.connect() as database:
            counts = self._fact_counts(database)
            rows = database.execute("SELECT * FROM entities").fetchall()
        listed = [self._entity_row(row, counts.get(row["key"], 0)) for row in rows if counts.get(row["key"])]
        return sorted(listed, key=lambda entity: (-entity["fact_count"], entity["key"]))

    def resolve_entity(self, name):
        """The entity key for a key, name, alias or repo name (following merges), or None."""
        raw = (name or "").strip().lower()
        with self.connect() as database:
            if raw.count(":") == 1 and "/" not in raw:
                redirect = database.execute("SELECT to_key FROM entity_redirects WHERE from_key = ?", (raw,)).fetchone()
                key = redirect[0] if redirect else raw
                return key if database.execute("SELECT 1 FROM entities WHERE key = ?", (key,)).fetchone() else None
            if raw == "owner":
                return "owner"
            wanted = normalize_name(raw)
            if not wanted:
                return None
            counts = self._fact_counts(database)
            matches = [row["key"] for row in database.execute("SELECT key, name, aliases FROM entities")
                       if wanted == row["name"] or wanted in json.loads(row["aliases"])]
            if not matches:
                redirect = database.execute("SELECT to_key FROM entity_redirects WHERE substr(from_key, instr(from_key, ':') + 1) = ?",
                                            (wanted,)).fetchone()
                return redirect[0] if redirect else None
        # A repo name most likely means the project; otherwise the entity with the most facts.
        return min(matches, key=lambda key: (not key.startswith("project:"), -counts.get(key, 0), key))

    def facts_for_entity(self, key):
        """Current facts whose topic belongs to exactly this key, newest first."""
        with self.connect() as database:
            rows = database.execute(f"{FACT_SELECT} WHERE {CURRENT} AND f.topic IS NOT NULL ORDER BY f.recorded_at DESC").fetchall()
        return [self.fact_dict(fact) for fact in rows if entity_key(fact["topic"]) == key]

    def entity(self, key, with_facts=True):
        """An entity with its current facts, newest first; follows merges. None if unknown.
        Without facts, `fact_count` is None and nothing but the entity row is read."""
        key = self.resolve_entity(key)
        if not key:
            return None
        with self.connect() as database:
            row = database.execute("SELECT * FROM entities WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        if not with_facts:
            return self._entity_row(row, None)
        facts = self.facts_for_entity(key)
        return dict(self._entity_row(row, len(facts)), facts=facts)

    def merge_entity(self, from_key, to_key):
        """Move every fact of one entity to another and send its future facts there too."""
        def normalized_key(key):
            key = (key or "").strip()
            return entity_key(normalize_topic(f"{key}:x")) if key.count(":") == 1 else None

        from_key, to_key = normalized_key(from_key), normalized_key(to_key)
        for key in (from_key, to_key):
            if not key or key == "owner":
                raise ValueError("entities are merged by kind:name key, and the owner cannot be merged")
        if from_key == to_key:
            raise ValueError("an entity cannot be merged into itself")
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            source = database.execute("SELECT * FROM entities WHERE key = ?", (from_key,)).fetchone()
            if not source:
                raise ValueError("unknown entity")
            if database.execute("SELECT 1 FROM entity_redirects WHERE from_key = ?", (to_key,)).fetchone():
                raise ValueError("the target was itself merged; merge into its current key")
            self._ensure_entities(database, [f"{to_key}:x"])
            database.execute("INSERT OR REPLACE INTO entity_redirects VALUES (?, ?, ?)", (from_key, to_key, timestamp()))
            database.execute("UPDATE entity_redirects SET to_key = ? WHERE to_key = ?", (to_key, from_key))
            prefix = f"{from_key}:"
            moved = [row[0] for row in database.execute("SELECT id FROM facts WHERE substr(topic, 1, ?) = ?", (len(prefix), prefix))]
            database.execute("UPDATE facts SET topic = ? || substr(topic, ?) WHERE substr(topic, 1, ?) = ?",
                             (to_key, len(from_key) + 1, len(prefix), prefix))
            # Their indexed topic and embedded text changed: drop them so the sync re-adds them.
            moved_set = set(moved)
            database.executemany("DELETE FROM facts_fts WHERE rowid = ?",
                                 [(row[0],) for row in database.execute("SELECT rowid, fact_id FROM facts_fts") if row[1] in moved_set])
            database.executemany("DELETE FROM fact_vectors WHERE fact_id = ?", [(fact_id,) for fact_id in moved])
            target = database.execute("SELECT aliases FROM entities WHERE key = ?", (to_key,)).fetchone()
            aliases = list(dict.fromkeys(json.loads(target[0]) + json.loads(source["aliases"])))
            database.execute("UPDATE entities SET aliases = ?, dirty = 1 WHERE key = ?", (json.dumps(aliases), to_key))
            database.execute("DELETE FROM entities WHERE key = ?", (from_key,))
            self._vector_version = next(self._versions)
            self._sync_index(database)
        return to_key

    def claim_dirty_entities(self, limit):
        """Due dirty entities, most facts first, marked clean so later changes mark them dirty again."""
        now = timestamp()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            counts = self._fact_counts(database)
            rows = database.execute("SELECT * FROM entities WHERE dirty = 1 AND (retry_at IS NULL OR retry_at <= ?)", (now,)).fetchall()
            chosen = sorted(rows, key=lambda row: (-counts.get(row["key"], 0), row["key"]))[:limit]
            database.executemany("UPDATE entities SET dirty = 0 WHERE key = ?", [(row["key"],) for row in chosen])
        return [self._entity_row(row, counts.get(row["key"], 0)) for row in chosen]

    def store_summary(self, key, summary, fact_ids):
        with self.connect() as database:
            database.execute("UPDATE entities SET summary = ?, summary_fact_ids = ?, summarized_at = ?, attempts = 0, retry_at = NULL WHERE key = ?",
                             (redact(summary) if summary else None, json.dumps(fact_ids), timestamp() if summary else None, key))

    def summary_failure(self, key):
        """Leave the entity dirty and retry after 1, 2, 4… minutes, up to an hour."""
        with self.connect() as database:
            attempts = database.execute("UPDATE entities SET attempts = attempts + 1, dirty = 1 WHERE key = ? RETURNING attempts", (key,)).fetchone()
            if attempts:
                delay = min(60 * 2 ** (attempts[0] - 1), MAX_RETRY_SECONDS)
                database.execute("UPDATE entities SET retry_at = ? WHERE key = ?",
                                 ((datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(), key))

    def add_alias(self, key, alias):
        alias = normalize_name(alias)
        if not alias:
            raise ValueError("alias is empty")
        with self.connect() as database:
            row = database.execute("SELECT aliases FROM entities WHERE key = ?", ((key or "").strip().lower(),)).fetchone()
            if not row:
                raise ValueError("unknown entity")
            aliases = list(dict.fromkeys(json.loads(row[0]) + [alias]))
            database.execute("UPDATE entities SET aliases = ? WHERE key = ?", (json.dumps(aliases), key.strip().lower()))
        return aliases

    def _entity_ranked(self, query, limit):
        """Current facts of entities the query names (by name or alias), newest first. The owner never counts as named."""
        with self.connect() as database:
            keys = {row["key"] for row in database.execute("SELECT key, name, aliases FROM entities WHERE key != 'owner'")
                    if any(named_in(query, name) for name in [row["name"], *json.loads(row["aliases"])])}
            if not keys:
                return []
            prefixes = [f"{key}:" for key in keys]
            clause = " OR ".join("substr(f.topic, 1, ?) = ?" for _ in prefixes)
            values = [part for prefix in prefixes for part in (len(prefix), prefix)]
            return [row[0] for row in database.execute(
                f"SELECT id FROM facts f WHERE ({clause}) AND {CURRENT} ORDER BY f.recorded_at DESC LIMIT ?", (*values, limit))]

    def recall(self, query="", limit=20, since=None, until=None, entity=None, mode="auto"):
        """Current facts for a query, best first, each with a `score`.

        Rankings from BM25, embeddings (when an embedder is attached and answers within a
        second) and entities the query names are fused by RRF. `since`/`until` keep facts whose
        event date falls in the window (undated facts are dropped only when a window is given);
        `entity` keeps only that entity's facts. Sets `last_recall_mode`.
        """
        if mode not in RECALL_MODES:
            raise ValueError("mode must be auto, keyword or hybrid")
        limit = max(1, min(int(limit), 100))
        try:
            start, end = event_time(since or None), event_time(until or None)
        except ValueError as error:
            raise ValueError("since and until must be ISO dates or timestamps") from error
        entity = (entity or "").strip().lower() or None
        if entity:
            entity = self.resolve_entity(entity) or entity
        filtered = bool(start or end or entity)

        def keep(fact):
            if entity and not entity_matches(fact["topic"], entity):
                return False
            if not (start or end):
                return True
            when = event_time(fact["occurred_at"]) if fact["occurred_at"] else None
            return bool(when) and (not start or when >= start) and (not end or when <= end)

        self.last_recall_mode = "keyword"
        if not match_expression(query):
            windowed = bool(start or end)
            prefix = "owner:" if entity == "owner" else f"{entity}:" if entity and ":" in entity else None
            where, values = (f" AND substr(f.topic, 1, ?) = ?", [len(prefix), prefix]) if prefix else ("", [])
            # Without a window (or a bare-name entity) the newest `limit` rows are the answer.
            bounded = not windowed and (not entity or prefix)
            with self.connect() as database:
                sql = f"{FACT_SELECT} WHERE {CURRENT}{where} ORDER BY f.recorded_at DESC" + (" LIMIT ?" if bounded else "")
                rows = database.execute(sql, values + ([limit] if bounded else [])).fetchall()
            recent = [dict(self.fact_dict(row), score=0.0) for row in rows]
            return [fact for fact in recent if keep(fact)][:limit]
        depth = FILTERED_CANDIDATES if filtered else CANDIDATES
        rankings = [self.keyword_ranked(query, depth)]
        if self.embedder and mode != "keyword":
            try:
                vector = self.embedder([query], timeout=QUERY_EMBED_TIMEOUT)[0]
                rankings.append(self.vectors.load(self).search(vector, depth))
                self.last_recall_mode = "hybrid"
            except Exception:
                pass  # embeddings unavailable: keyword results, reported as such
        rankings.append(self._entity_ranked(query, depth))
        fused = rrf([ranking for ranking in rankings if ranking])
        found = self._facts_by_id([fact_id for fact_id, _ in fused])
        results = [dict(found[fact_id], score=round(score, 6)) for fact_id, score in fused if fact_id in found]
        return [fact for fact in results if keep(fact)][:limit]

    def recall_legacy(self, query="", limit=20):
        """Word-counting recall as before the keyword index; kept for evaluation."""
        terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)[:12]
        limit = max(1, min(int(limit), 100))
        with self.connect() as database:
            rows = database.execute(
                "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE fact_id = f.id) AS source_ids "
                "FROM facts f JOIN sources s ON s.id = f.source_id "
                "WHERE NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id) "
                "ORDER BY f.recorded_at DESC"
            ).fetchall()
        results = [self.fact_dict(row) for row in rows if not terms or any(term in row["text"].lower() for term in terms)]
        if terms:
            results.sort(key=lambda fact: sum(term in fact["text"].lower() for term in terms), reverse=True)
        return results[:limit]

    def candidates(self, text, limit=100):
        """Current facts most related to a source, so updates can reach older facts."""
        words = {word for word in re.findall(r"\w+", text.lower(), flags=re.UNICODE) if len(word) > 2}
        with self.connect() as database:
            rows = database.execute(
                "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE fact_id = f.id) AS source_ids "
                "FROM facts f JOIN sources s ON s.id = f.source_id "
                "WHERE NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id) "
                "ORDER BY f.recorded_at DESC"
            ).fetchall()
        facts = [self.fact_dict(row) for row in rows]
        def overlap(fact):
            return len(words & set(re.findall(r"\w+", f"{fact['text']} {fact['topic'] or ''}".lower(), flags=re.UNICODE)))
        return sorted(facts, key=overlap, reverse=True)[:limit]

    def correct(self, fact_id, text):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is required")
        text = redact(text)
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            old = database.execute(
                "SELECT * FROM facts f WHERE id = ? AND NOT EXISTS (SELECT 1 FROM facts child WHERE child.supersedes = f.id)",
                (fact_id,),
            ).fetchone()
            if old is None:
                raise ValueError("fact is missing or already superseded")
            source_id = uuid.uuid4().hex
            fact_id = uuid.uuid4().hex
            now = timestamp()
            database.execute(
                "INSERT INTO sources(id, agent, external_id, text, digest, recorded_at, status) VALUES (?, 'owner', ?, ?, ?, ?, 'done')",
                (source_id, source_id, text.strip(), hashlib.sha256(text.encode()).hexdigest(), now),
            )
            database.execute(
                "INSERT INTO facts(id, text, occurred_at, recorded_at, source_id, supersedes, topic) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fact_id, text.strip(), old["occurred_at"], now, source_id, old["id"], old["topic"]),
            )
            database.execute("INSERT INTO fact_sources VALUES (?, ?)", (fact_id, source_id))
            self._sync_index(database)
            return fact_id

    def delete_source(self, source_id):
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("DELETE FROM fact_sources WHERE source_id = ?", (source_id,))
            for row in database.execute("SELECT id FROM facts WHERE source_id = ?", (source_id,)).fetchall():
                alternative = database.execute("SELECT source_id FROM fact_sources WHERE fact_id = ? ORDER BY source_id LIMIT 1", (row["id"],)).fetchone()
                if alternative:
                    database.execute("UPDATE facts SET source_id = ? WHERE id = ?", (alternative["source_id"], row["id"]))
                    continue
                # Read the live predecessor: an earlier iteration may have deleted the original one.
                supersedes = database.execute("SELECT supersedes FROM facts WHERE id = ?", (row["id"],)).fetchone()["supersedes"]
                database.execute("UPDATE facts SET supersedes = ? WHERE supersedes = ?", (supersedes, row["id"]))
                database.execute("DELETE FROM facts WHERE id = ?", (row["id"],))
            database.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            self._sync_index(database)

    def backup(self, target):
        target = Path(target)
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with self.connect() as database, sqlite3.connect(target) as destination:
                database.backup(destination)
        except Exception:
            target.unlink(missing_ok=True)
            raise
