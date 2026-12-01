import hashlib
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .redaction import redact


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


class Memory:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                    text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', error TEXT,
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
            database.execute("INSERT OR IGNORE INTO fact_sources SELECT id, source_id FROM facts")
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

    def pending(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute(
                "SELECT * FROM sources WHERE status != 'done' ORDER BY recorded_at"
            )]

    def source_status(self, source_id):
        with self.connect() as database:
            row = database.execute("SELECT status FROM sources WHERE id = ?", (source_id,)).fetchone()
            return row["status"] if row else None

    def sources(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM sources ORDER BY recorded_at DESC")]

    def failure(self, source_id, error):
        with self.connect() as database:
            database.execute("UPDATE sources SET status = 'failed', error = ? WHERE id = ? AND status != 'done'", (str(error)[:500], source_id))

    def apply(self, source_id, facts):
        if not isinstance(facts, list):
            raise ValueError("facts must be a list")
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get("text"), str) or not fact["text"].strip():
                raise ValueError("each fact needs nonempty text")
            event_time(fact.get("occurred_at"))
            if fact.get("topic") is not None and (not isinstance(fact["topic"], str) or len(fact["topic"]) > 200):
                raise ValueError("topic must be a short string")
            if fact.get("supersedes") is not None and not isinstance(fact["supersedes"], str):
                raise ValueError("supersedes must be a fact id")
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            source = database.execute("SELECT status FROM sources WHERE id = ?", (source_id,)).fetchone()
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
                topic = redact((fact.get("topic") or "").strip()).casefold() or None
                if not predecessor or not topic or topic != predecessor["topic"] or not new_time or not old_time or new_time <= old_time:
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
            database.execute("UPDATE sources SET status = 'done', error = NULL WHERE id = ?", (source_id,))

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

    def recall(self, query="", limit=20):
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
                "INSERT INTO sources VALUES (?, 'owner', ?, ?, ?, ?, 'done', NULL)",
                (source_id, source_id, text.strip(), hashlib.sha256(text.encode()).hexdigest(), now),
            )
            database.execute(
                "INSERT INTO facts(id, text, occurred_at, recorded_at, source_id, supersedes, topic) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fact_id, text.strip(), old["occurred_at"], now, source_id, old["id"], old["topic"]),
            )
            database.execute("INSERT INTO fact_sources VALUES (?, ?)", (fact_id, source_id))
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
