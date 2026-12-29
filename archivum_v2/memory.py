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

from .claims import claim_subject, claim_topic, may_replace, member_key
from .entities import entity_key, entity_matches, named_in, normalize_name
from .migrations import add_vault, run as run_migrations
from .redaction import redact
from .replacing import happened_order, is_later, may_be_past, moment, session_times
from .put_together import RARE, RARE_SHARE, from_known
from .repos import canonical_repo
from .search import VectorIndex, normalized, passages, related, rrf
from .session_schema import migrate as migrate_session_search
from .sign_out import sign_out
from .speakers import OWNER, may_replace_by_speaker, speakers, under_one_name
from .topics import normalize_topic


MAX_RETRY_SECONDS = 3600
# Candidates taken from each ranking before fusion; a window or entity filter looks deeper.
CANDIDATES = 50
FILTERED_CANDIDATES = 500
QUERY_EMBED_TIMEOUT = 1.0
RECALL_MODES = {"auto", "keyword", "hybrid"}
FTS_SCHEMA = "CREATE VIRTUAL TABLE facts_fts USING fts5(fact_id UNINDEXED, text, topic, tokenize='porter unicode61')"
SCOPED_FTS_SCHEMA = "CREATE VIRTUAL TABLE facts_fts USING fts5(fact_id UNINDEXED, scope_id UNINDEXED, text, topic, tokenize='porter unicode61')"
DEFAULT_SCOPE = "private:owner"
DEFAULT_USER = "owner"


def is_record(fact):
    return fact["kind"] in ("problem", "fix") and fact["agent"] == RECORD_AGENT


class SourceConflict(ValueError):
    pass


class NotYourClaim(ValueError):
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


# What the owner can approve per agent token. Every agent starts with none; the owner role has all.
PERMISSIONS = ("sessions", "pages")
RECORD_AGENT = "record"  # the source of a problem or fix that was recorded deliberately
# The same test as `is_record`, as SQL over `facts f`.
RECORD = f"f.kind IN ('problem', 'fix') AND (SELECT agent FROM sources WHERE id = f.source_id) = '{RECORD_AGENT}'"
# For a row `fs` of fact_sources: the text says the fact itself; the model did not put it together from known ones.
SAYS_IT = "NOT EXISTS (SELECT 1 FROM put_together p WHERE p.fact_id = fs.fact_id AND p.source_id = fs.source_id)"
CURRENT = "NOT EXISTS (SELECT 1 FROM facts child WHERE child.scope_id = f.scope_id AND child.supersedes = f.id)"
FACT_SELECT = (
    "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE scope_id = f.scope_id AND fact_id = f.id) AS source_ids "
    "FROM facts f JOIN sources s ON s.id = f.source_id AND s.scope_id = f.scope_id "
)


def match_expression(query):
    """An FTS5 query matching any of the query's words, safe for any input."""
    terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)[:24]
    return " OR ".join(f'"{term}"' for term in dict.fromkeys(terms))


def keyword_key(word):
    """Small stemming key for scoped keyword recall; mirrors the old porter tokenizer's common cases."""
    word = word.lower()
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[:-len(suffix)]
    return word


def require_scope(scope_id):
    if not isinstance(scope_id, str) or not scope_id.strip():
        raise ValueError("scope_id is required")
    scope_id = scope_id.strip()
    if scope_id != "company" and not scope_id.startswith("private:"):
        raise ValueError("scope_id must be company or private:<user_id>")
    return scope_id


class Memory:
    def __init__(self, path):
        self.path = Path(path)
        self.embedder, self.vectors = None, VectorIndex()
        self.company_provider_approved = False
        self.managers = ()  # names that open a message with "From <name>": such a message is not the owner's
        self.piece_limits = {}  # source id -> piece size, for texts that are partly read: a success clears the error that says it
        self._versions = itertools.count(1)  # next() is atomic, unlike += from several threads
        self._vector_version = 0
        self._local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as database:
            database.execute("PRAGMA foreign_keys = OFF")
            database.executescript("""
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    agent TEXT NOT NULL, external_id TEXT NOT NULL,
                    text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                    processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                    author_id TEXT NOT NULL DEFAULT 'owner', client_id TEXT, project_id TEXT,
                    repo_id TEXT, branch TEXT, session_id TEXT, kind TEXT NOT NULL DEFAULT 'session',
                    UNIQUE(scope_id, agent, external_id)
                );
                CREATE TABLE IF NOT EXISTS facts (
                    id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    text TEXT NOT NULL, occurred_at TEXT,
                    recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                    supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT,
                    author_id TEXT NOT NULL DEFAULT 'owner', project_id TEXT,
                    kind TEXT NOT NULL DEFAULT 'fact', status TEXT
                );
                CREATE INDEX IF NOT EXISTS facts_supersedes ON facts(supersedes);
                CREATE INDEX IF NOT EXISTS facts_source ON facts(source_id);
                CREATE TABLE IF NOT EXISTS fact_sources (
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    PRIMARY KEY (fact_id, source_id)
                );
                CREATE TABLE IF NOT EXISTS clients (
                    id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT,
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    user_id TEXT NOT NULL DEFAULT 'owner', permitted_audiences TEXT NOT NULL DEFAULT '["private:owner"]',
                    purpose TEXT
                );
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, handle TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'active', workspace_role TEXT NOT NULL DEFAULT 'member'
                );
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, label TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repo_mappings (
                    canonical_host_owner_repo TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS company_settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
                );
            """)
            database.execute("BEGIN EXCLUSIVE")
            self._run_migrations(database)
            if "topic" not in {row["name"] for row in database.execute("PRAGMA table_info(facts)")}:
                database.execute("ALTER TABLE facts ADD COLUMN topic TEXT")
            client_columns = {row["name"] for row in database.execute("PRAGMA table_info(clients)")}
            if "scope_id" not in client_columns:
                database.execute("ALTER TABLE clients ADD COLUMN scope_id TEXT NOT NULL DEFAULT 'private:owner'")
            source_columns = {row["name"] for row in database.execute("PRAGMA table_info(sources)")}
            for name, kind in (("processed", "INTEGER NOT NULL DEFAULT 0"), ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("retry_at", "TEXT")):
                if name not in source_columns:
                    database.execute(f"ALTER TABLE sources ADD COLUMN {name} {kind}")
            database.execute("INSERT OR IGNORE INTO fact_sources(scope_id, fact_id, source_id) SELECT scope_id, id, source_id FROM facts")
            database.executescript("""
                CREATE TABLE IF NOT EXISTS entities (
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
                    summary TEXT, summary_fact_ids TEXT, summarized_at TEXT,
                    dirty INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT
                );
                CREATE TABLE IF NOT EXISTS entity_redirects (from_key TEXT PRIMARY KEY, to_key TEXT NOT NULL, created_at TEXT NOT NULL);
            """)
            # replacements: why a fact replaced another; undoing deletes the row. replacement_sources: the session that
            # led to it; a table of its own, because earlier versions write rows of four values to `replacements`.
            # restored_facts: what the owner made current again. replacement_checks: how long the model took to answer, without any content.
            # reworded_facts: what a cleanup changed, with the old text and the sources at that time, so that it can be undone.
            # put_together: facts that the model filled up from known ones; they hide no other fact.
            # `IF NOT EXISTS` and no new schema version: the previous release ignores these tables, so it can still open the file.
            database.executescript("""
                CREATE TABLE IF NOT EXISTS replacements (
                    fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE,
                    old_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    reason TEXT, replaced_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replacement_sources (
                    fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE, old_id TEXT NOT NULL, source_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS restored_facts (
                    fact_id TEXT PRIMARY KEY REFERENCES facts(id) ON DELETE CASCADE, restored_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reworded_facts (
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE, run TEXT NOT NULL, old_text TEXT NOT NULL, new_text TEXT NOT NULL,
                    sources TEXT NOT NULL, reworded_at TEXT NOT NULL, PRIMARY KEY (fact_id, run)
                );
                CREATE TABLE IF NOT EXISTS put_together (
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    found_at TEXT NOT NULL, PRIMARY KEY (fact_id, source_id)
                );
                CREATE TABLE IF NOT EXISTS replacement_checks (
                    checked_at TEXT NOT NULL, pairs INTEGER NOT NULL, approved INTEGER NOT NULL, seconds REAL NOT NULL, error TEXT
                );
            """)
            self._ensure_entities(database, [row[0] for row in database.execute("SELECT DISTINCT topic FROM facts WHERE topic IS NOT NULL")])
            database.execute("CREATE TABLE IF NOT EXISTS fact_vectors (fact_id TEXT PRIMARY KEY, model TEXT NOT NULL, vector BLOB NOT NULL)")
            existing = database.execute("SELECT sql FROM sqlite_master WHERE name = 'facts_fts'").fetchone()
            if existing and existing[0] not in (SCOPED_FTS_SCHEMA,):
                database.execute("DROP TABLE facts_fts")  # an older tokenizer; rebuilt below
                existing = None
            if not existing:
                database.execute(SCOPED_FTS_SCHEMA)
            self._sync_index(database)
        self.path.chmod(0o600)

    def _run_migrations(self, database):
        run_migrations(database, (
            (1, self._ensure_scope_columns),
            (2, self._ensure_metadata_columns),
            (3, self._review_legacy_state),
            (4, self._ensure_company_settings),
            (5, migrate_session_search),
            (6, add_vault),
        ))
        database.execute(
            "INSERT OR IGNORE INTO users(id, handle, display_name, state, workspace_role) VALUES (?, ?, ?, 'active', 'admin')",
            (DEFAULT_USER, DEFAULT_USER, "Owner"),
        )

    @staticmethod
    def _has_table(database, name):
        return (
            database.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            ).fetchone()
            is not None
        )

    def _review_legacy_state(self, database):
        if self._has_table(database, "clients") and self._has_table(database, "sources"):
            database.execute("""
                UPDATE sources
                SET client_id = substr(external_id, 1, instr(external_id, '/') - 1)
                WHERE client_id IS NULL
                  AND instr(external_id, '/') > 1
                  AND EXISTS (
                    SELECT 1 FROM clients
                    WHERE clients.id = substr(sources.external_id, 1, instr(sources.external_id, '/') - 1)
                  )
            """)
        if self._has_table(database, "entities"):
            database.execute(
                "UPDATE entities SET summary = NULL, summary_fact_ids = NULL, summarized_at = NULL, dirty = 1, attempts = 0, retry_at = NULL"
            )
        if self._has_table(database, "fact_vectors"):
            database.execute("DELETE FROM fact_vectors")
        for table in ("oauth_tokens", "oauth_codes", "oauth_requests"):
            if self._has_table(database, table):
                database.execute(f"DELETE FROM {table}")

    def _ensure_scope_columns(self, database):
        source_columns = {row["name"] for row in database.execute("PRAGMA table_info(sources)")}
        if "scope_id" not in source_columns:
            database.execute("ALTER TABLE sources ADD COLUMN scope_id TEXT NOT NULL DEFAULT 'private:owner'")
            source_columns.add("scope_id")
        for name, kind in (("processed", "INTEGER NOT NULL DEFAULT 0"), ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("retry_at", "TEXT")):
            if name not in source_columns:
                database.execute(f"ALTER TABLE sources ADD COLUMN {name} {kind}")
                source_columns.add(name)
        indexes = database.execute("PRAGMA index_list(sources)").fetchall()
        has_scoped_unique = False
        has_unscoped_unique = False
        for index in indexes:
            if not index["unique"]:
                continue
            columns = [row["name"] for row in database.execute(f"PRAGMA index_info({index['name']})")]
            has_scoped_unique = has_scoped_unique or columns == ["scope_id", "agent", "external_id"]
            has_unscoped_unique = has_unscoped_unique or columns == ["agent", "external_id"]
        if has_unscoped_unique and not has_scoped_unique:
            self._recover_table_rebuild(database, "sources", "sources_new")
            database.execute("PRAGMA foreign_keys = OFF")
            database.execute("""
                CREATE TABLE sources_new (
                    id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    agent TEXT NOT NULL, external_id TEXT NOT NULL,
                    text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                    processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                    UNIQUE(scope_id, agent, external_id)
                )
            """)
            database.execute("""
                INSERT INTO sources_new(id, scope_id, agent, external_id, text, digest, recorded_at, status, error, processed, attempts, retry_at)
                SELECT id, scope_id, agent, external_id, text, digest, recorded_at, status, error, processed, attempts, retry_at FROM sources
            """)
            database.execute("DROP TABLE sources")
            database.execute("ALTER TABLE sources_new RENAME TO sources")
            database.execute("PRAGMA foreign_keys = ON")
        fact_columns = {row["name"] for row in database.execute("PRAGMA table_info(facts)")}
        if "scope_id" not in fact_columns:
            database.execute("ALTER TABLE facts ADD COLUMN scope_id TEXT NOT NULL DEFAULT 'private:owner'")

    @staticmethod
    def _recover_table_rebuild(database, table, temporary):
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if temporary not in tables:
            return
        table_count = database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if table in tables else 0
        temporary_count = database.execute(f"SELECT COUNT(*) FROM {temporary}").fetchone()[0]
        if table_count == 0 and temporary_count > 0:
            database.execute("PRAGMA foreign_keys = OFF")
            if table in tables:
                database.execute(f"DROP TABLE {table}")
            database.execute(f"ALTER TABLE {temporary} RENAME TO {table}")
            database.execute("PRAGMA foreign_keys = ON")
        else:
            database.execute(f"DROP TABLE {temporary}")

    def _ensure_metadata_columns(self, database):
        for table, additions in {
            "sources": (
                ("author_id", "TEXT NOT NULL DEFAULT 'owner'"),
                ("client_id", "TEXT"),
                ("project_id", "TEXT"),
                ("repo_id", "TEXT"),
                ("branch", "TEXT"),
                ("session_id", "TEXT"),
                ("kind", "TEXT NOT NULL DEFAULT 'session'"),
            ),
            "facts": (
                ("author_id", "TEXT NOT NULL DEFAULT 'owner'"),
                ("project_id", "TEXT"),
                ("kind", "TEXT NOT NULL DEFAULT 'fact'"),
                ("status", "TEXT"),
            ),
            "clients": (
                ("user_id", "TEXT NOT NULL DEFAULT 'owner'"),
                ("permitted_audiences", "TEXT NOT NULL DEFAULT '[\"private:owner\"]'"),
                ("purpose", "TEXT"),
            ),
        }.items():
            columns = {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}
            for name, kind in additions:
                if name not in columns:
                    database.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

        columns = {row["name"] for row in database.execute("PRAGMA table_info(fact_sources)")}
        if "scope_id" not in columns:
            self._recover_table_rebuild(database, "fact_sources", "fact_sources_new")
            database.execute("PRAGMA foreign_keys = OFF")
            database.execute("""
                CREATE TABLE fact_sources_new (
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    PRIMARY KEY (fact_id, source_id)
                )
            """)
            database.execute("""
                INSERT INTO fact_sources_new(scope_id, fact_id, source_id)
                SELECT COALESCE(f.scope_id, 'private:owner'), fs.fact_id, fs.source_id
                FROM fact_sources fs LEFT JOIN facts f ON f.id = fs.fact_id
            """)
            database.execute("DROP TABLE fact_sources")
            database.execute("ALTER TABLE fact_sources_new RENAME TO fact_sources")
            database.execute("PRAGMA foreign_keys = ON")

    def _ensure_company_settings(self, database):
        database.execute("""
            CREATE TABLE IF NOT EXISTS company_settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)

    @contextmanager
    def connect(self):
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys = ON")
        database.execute("PRAGMA secure_delete = ON")  # overwrite deleted text instead of leaving it in the file
        try:
            yield database
            database.commit()
        except Exception:
            database.rollback()
            raise
        finally:
            database.close()

    def upsert_user(self, handle, display_name, *, state=None, workspace_role="member"):
        if not isinstance(handle, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", handle):
            raise ValueError("user handle must be lowercase letters, numbers, underscore or dash")
        if not isinstance(display_name, str) or not display_name.strip():
            raise ValueError("display_name is required")
        if state is not None and state not in ("active", "disabled") or workspace_role not in ("admin", "member"):
            raise ValueError("valid user state and workspace role are required")
        if handle == DEFAULT_USER and state == "disabled":
            raise ValueError("owner cannot be disabled")
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            existing = database.execute("SELECT state FROM users WHERE id = ?", (handle,)).fetchone()
            if not existing and any(member_key(other) == member_key(handle) for other in self._members(database)):
                raise ValueError("user handle is too similar to an existing one")
            state = state or (existing["state"] if existing else "active")
            database.execute(
                "INSERT INTO users(id, handle, display_name, state, workspace_role) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET handle = excluded.handle, display_name = excluded.display_name, "
                "state = excluded.state, workspace_role = excluded.workspace_role",
                (handle, handle, display_name.strip(), state, workspace_role),
            )
            row = database.execute("SELECT * FROM users WHERE id = ?", (handle,)).fetchone()
        return dict(row)

    @staticmethod
    def _members(database):
        return [row[0] for row in database.execute("SELECT id FROM users")]

    def users(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM users ORDER BY handle")]

    def projects(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM projects ORDER BY slug")]

    def upsert_project(self, slug, label):
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", slug):
            raise ValueError("project slug must be lowercase letters, numbers or dash")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("project label is required")
        with self.connect() as database:
            existing = database.execute("SELECT id FROM projects WHERE slug = ?", (slug,)).fetchone()
            project_id = existing["id"] if existing else uuid.uuid4().hex
            database.execute(
                "INSERT INTO projects(id, slug, label) VALUES (?, ?, ?) "
                "ON CONFLICT(slug) DO UPDATE SET label = excluded.label",
                (project_id, slug, label.strip()),
            )
            row = database.execute("SELECT * FROM projects WHERE slug = ?", (slug,)).fetchone()
        return dict(row)

    def project(self, slug_or_id):
        with self.connect() as database:
            row = database.execute("SELECT * FROM projects WHERE id = ? OR slug = ?", (slug_or_id, slug_or_id)).fetchone()
        return dict(row) if row else None

    def map_repo(self, canonical_host_owner_repo, project_slug_or_id):
        if not isinstance(canonical_host_owner_repo, str) or not canonical_host_owner_repo.strip():
            raise ValueError("canonical repository is required")
        project = self.project(project_slug_or_id)
        if not project:
            raise ValueError("unknown project")
        canonical = canonical_repo(canonical_host_owner_repo)
        with self.connect() as database:
            database.execute(
                "INSERT INTO repo_mappings(canonical_host_owner_repo, project_id, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(canonical_host_owner_repo) DO UPDATE SET project_id = excluded.project_id",
                (canonical, project["id"], timestamp()),
            )
            row = database.execute("SELECT * FROM repo_mappings WHERE canonical_host_owner_repo = ?", (canonical,)).fetchone()
        return dict(row)

    def unmap_repo(self, repo):
        with self.connect() as database:
            return database.execute("DELETE FROM repo_mappings WHERE canonical_host_owner_repo = ?", (canonical_repo(repo),)).rowcount > 0

    def repo_mapping(self, canonical_host_owner_repo):
        canonical = canonical_repo(canonical_host_owner_repo)
        with self.connect() as database:
            row = database.execute("SELECT * FROM repo_mappings WHERE canonical_host_owner_repo = ?", (canonical,)).fetchone()
            if not row and canonical and "/" not in canonical:
                matches = [candidate for candidate in database.execute("SELECT * FROM repo_mappings")
                           if normalize_name(candidate["canonical_host_owner_repo"]) == normalize_name(canonical)]
                row = matches[0] if len(matches) == 1 else None
        return dict(row) if row else None

    def repo_mappings(self):
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM repo_mappings ORDER BY canonical_host_owner_repo")]

    def set_company_capture_paused(self, paused):
        value = "1" if paused else "0"
        with self.connect() as database:
            database.execute(
                "INSERT INTO company_settings(key, value, updated_at) VALUES ('capture_paused', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (value, timestamp()),
            )
        return {"paused": paused}

    def company_capture_paused(self):
        with self.connect() as database:
            row = database.execute("SELECT value FROM company_settings WHERE key = 'capture_paused'").fetchone()
        return bool(row and row["value"] == "1")

    def capture(
        self,
        agent,
        external_id,
        text,
        scope_id=DEFAULT_SCOPE,
        *,
        author_id=DEFAULT_USER,
        client_id=None,
        project_id=None,
        repo_id=None,
        branch=None,
        session_id=None,
        kind="session",
        on_insert=None,
    ):
        """Store a source once. `on_insert(database, source_id)` runs in the same transaction, only when it is new."""
        if not all(isinstance(value, str) and value.strip() for value in (agent, external_id, text)):
            raise ValueError("agent, external_id and text are required")
        scope_id = require_scope(scope_id)
        if kind not in ("session", "manual", "page"):
            raise ValueError("source kind must be session, manual or page")
        text = redact(text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if project_id and not database.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
                raise ValueError("unknown project")
            if author_id and not database.execute("SELECT 1 FROM users WHERE id = ?", (author_id,)).fetchone():
                raise ValueError("unknown author")
            existing = database.execute(
                "SELECT id, digest FROM sources WHERE scope_id = ? AND agent = ? AND external_id = ?",
                (scope_id, agent, external_id),
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise SourceConflict("source id already has different content")
                return existing["id"]
            source_id = uuid.uuid4().hex
            database.execute(
                "INSERT INTO sources(id, scope_id, agent, external_id, text, digest, recorded_at, author_id, client_id, project_id, repo_id, branch, session_id, kind) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source_id, scope_id, agent, external_id, text, digest, timestamp(), author_id, client_id, project_id, repo_id, branch, session_id, kind),
            )
            if on_insert:
                on_insert(database, source_id)
            return source_id

    def issue_client(self, label, role, bootstrap=False, scope_id=DEFAULT_SCOPE, user_id=DEFAULT_USER, permitted_audiences=None, purpose=None, replace_owner=False):
        """`replace_owner` first revokes this user's owner tokens and clears every console login, in the same step."""
        if not isinstance(label, str) or not label.strip() or len(label) > 100 or role not in ("owner", "agent"):
            raise ValueError("valid label and role are required")
        scope_id = require_scope(scope_id)
        user_id = user_id or DEFAULT_USER
        audiences = permitted_audiences or [scope_id]
        for audience in audiences:
            require_scope(audience)
        if scope_id.startswith("private:") and scope_id != f"private:{user_id}":
            raise ValueError("private client scope must match user")
        if audiences != [scope_id]:
            raise ValueError("permitted audiences must match the client scope")
        token = "av2_" + secrets.token_urlsafe(32)
        client_id = uuid.uuid4().hex
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if not database.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
                raise ValueError("unknown user")
            if replace_owner:
                database.execute("UPDATE clients SET revoked_at = ? WHERE role = 'owner' AND user_id = ? AND revoked_at IS NULL", (timestamp(), user_id))
                sign_out(database, passkeys=True)
            elif bootstrap and database.execute("SELECT 1 FROM clients WHERE role = 'owner' AND revoked_at IS NULL").fetchone():
                raise ValueError("an active owner already exists")
            database.execute(
                "INSERT INTO clients(id, label, role, token_hash, created_at, revoked_at, scope_id, user_id, permitted_audiences, purpose) "
                "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (client_id, label.strip(), role, hashlib.sha256(token.encode()).hexdigest(), timestamp(), scope_id, user_id, json.dumps(audiences), purpose),
            )
        return {"id": client_id, "label": label.strip(), "role": role, "token": token}

    def authenticate(self, token):
        with self.connect() as database:
            row = database.execute(
                "SELECT c.id, c.label, c.role, c.scope_id, c.user_id, c.permitted_audiences, c.purpose, c.permissions "
                "FROM clients c JOIN users u ON u.id = c.user_id "
                "WHERE c.token_hash = ? AND c.revoked_at IS NULL AND u.state = 'active'",
                (hashlib.sha256(token.encode()).hexdigest(),),
            ).fetchone()
            return self._client_dict(row) if row else None

    def clients(self, scope_id=DEFAULT_SCOPE):
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            return [self._client_dict(row) for row in database.execute(
                "SELECT id, label, role, scope_id, user_id, permitted_audiences, purpose, permissions, created_at, revoked_at FROM clients WHERE scope_id = ? ORDER BY created_at",
                (scope_id,),
            )]

    def client(self, client_id):
        with self.connect() as database:
            row = database.execute(
                "SELECT id, label, role, scope_id, user_id, permitted_audiences, purpose, permissions, created_at, revoked_at FROM clients WHERE id = ?",
                (client_id,),
            ).fetchone()
        return self._client_dict(row) if row else None

    @staticmethod
    def _client_dict(row):
        client = dict(row)
        client["permitted_audiences"] = json.loads(client["permitted_audiences"])
        granted = json.loads(client["permissions"])
        client["permissions"] = [name for name in PERMISSIONS if client["role"] == "owner" or name in granted]
        return client

    def set_permission(self, client_id, permission, granted, scope_id=DEFAULT_SCOPE):
        """Grant one named permission to an active agent of this audience, or withdraw it.
        Returns the names it now holds, or None when there is no such agent."""
        if permission not in PERMISSIONS:
            raise ValueError("unknown permission")
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT role, permitted_audiences, permissions FROM clients WHERE id = ? AND scope_id = ? AND role = 'agent' AND revoked_at IS NULL",
                                   (client_id, require_scope(scope_id))).fetchone()
            if not row:
                return None
            held = set(json.loads(row["permissions"])) - {permission} | ({permission} if granted else set())
            stored = json.dumps(sorted(held))
            database.execute("UPDATE clients SET permissions = ? WHERE id = ?", (stored, client_id))
            return self._client_dict({**dict(row), "permissions": stored})["permissions"]

    def revoke_client(self, client_id, scope_id=None, clear_logins=False):
        """`clear_logins` also signs every browser out of the console and removes its passkeys, in the same step."""
        with self.connect() as database:
            if scope_id is None:
                revoked = database.execute("UPDATE clients SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (timestamp(), client_id)).rowcount > 0
            else:
                revoked = database.execute(
                    "UPDATE clients SET revoked_at = ? WHERE id = ? AND scope_id = ? AND revoked_at IS NULL",
                    (timestamp(), client_id, require_scope(scope_id)),
                ).rowcount > 0
            if revoked and clear_logins:
                sign_out(database, passkeys=True)
            return revoked

    def pending(self, due_only=False):
        """Unfinished sources; `due_only` leaves out those still waiting to be retried."""
        with self.connect() as database:
            rows = [dict(row) for row in database.execute("SELECT * FROM sources WHERE status != 'done' ORDER BY recorded_at")]
        now = timestamp()
        return [row for row in rows if not due_only or not row["retry_at"] or row["retry_at"] <= now]

    def source_status(self, source_id, scope_id=None):
        with self.connect() as database:
            if scope_id is None:
                row = database.execute("SELECT status FROM sources WHERE id = ?", (source_id,)).fetchone()
            else:
                row = database.execute("SELECT status FROM sources WHERE id = ? AND scope_id = ?", (source_id, require_scope(scope_id))).fetchone()
            return row["status"] if row else None

    def source(self, source_id, scope_id=None):
        with self.connect() as database:
            if scope_id is None:
                row = database.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
            else:
                row = database.execute("SELECT * FROM sources WHERE id = ? AND scope_id = ?", (source_id, require_scope(scope_id))).fetchone()
        return dict(row) if row else None

    def sources(self, scope_id=DEFAULT_SCOPE):
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            return [dict(row) for row in database.execute("SELECT * FROM sources WHERE scope_id = ? ORDER BY recorded_at DESC", (scope_id,))]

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

    @staticmethod
    def _said_at(source, end):
        """When the piece up to `end` was said: its last message, or the text's arrival if that is earlier or no time is given."""
        said, arrived = session_times(source["text"], source["processed"], end), moment(source["recorded_at"])
        return min(time for time in (said and said[1], arrived, datetime.now(timezone.utc)) if time)

    @staticmethod
    def _said_later(database, fact, source_id, text, start, end):
        """Whether text[start:end] was said after everything that stated `fact`. None when a time is missing."""
        others = database.execute(
            "SELECT s.agent, s.text, s.recorded_at FROM fact_sources fs JOIN sources s ON s.id = fs.source_id WHERE fs.fact_id = ? AND s.id != ?",
            (fact["id"], source_id)).fetchall()
        if not others:
            return True  # an earlier piece of this same session
        said = session_times(text, start, end)
        # The owner's correction has no session: it was said when it was made. Only a text that is certainly later may replace it.
        corrected = [moment(row["recorded_at"]) for row in others if row["agent"] == "owner"]
        if corrected and (not said or said[0] <= max(corrected)):
            return False
        times = corrected + [(session_times(row["text"]) or (None, None))[1] for row in others if row["agent"] != "owner"]
        return said[0] > max(times) if said and all(times) else None

    @staticmethod
    def _stated_in(database, fact_id):
        return database.execute(
            "SELECT DISTINCT s.id, s.agent, s.recorded_at, s.text FROM facts f JOIN facts same ON same.scope_id = f.scope_id AND same.project_id IS f.project_id "
            "AND same.text = f.text COLLATE NOCASE JOIN fact_sources fs ON fs.fact_id = same.id JOIN sources s ON s.id = fs.source_id WHERE f.id = ?", (fact_id,))

    def _who(self, database, fact_id, but=None, after=None):
        """Who spoke in each text that stated a fact, also in the same words with another date: that is a row of its own.

        With `after`, only in the texts that certainly began after that time, and not in the source `but`."""
        def counts(row):
            began = moment(row["recorded_at"]) if row["agent"] == "owner" else (session_times(row["text"]) or (None,))[0]
            return row["id"] != but and began is not None and began > after
        rows = self._stated_in(database, fact_id)
        return [speakers(row["text"], managers=self.managers) for row in rows if after is None or counts(row)]

    def under_one_name(self, fact, other):
        """The words in which the check compares a stored private fact with the text `other`. What is stored stays as it is."""
        with self.connect() as database:
            return under_one_name(fact["text"], other, [row["text"] for row in self._stated_in(database, fact["id"])], self.managers)

    def owner_may_have_said(self, fact_id):
        """Whether a stored fact comes from a text with a message that may be the owner's."""
        if not fact_id:
            return False
        with self.connect() as database:
            return any(not who or OWNER in who for who in self._who(database, fact_id))

    def _may_replace(self, *arguments):
        return not self._stopped_by(*arguments)

    def _stopped_by(self, database, source_id, source, fact, topic, old, end):
        """None when a private fact from this piece is certainly later than `old`, a current fact it wants to replace, else what speaks against it.

        Never when the owner restored `old` before: the model would likely make the same mistake again. Its text is
        compared, because restating a fact with a newer date gives it a new row."""
        if database.execute("SELECT 1 FROM restored_facts r JOIN facts f ON f.id = r.fact_id WHERE f.scope_id = ? AND f.text = ? COLLATE NOCASE",
                            (old["scope_id"], old["text"])).fetchone():
            return "restored"
        if may_be_past(fact["text"], fact.get("occurred_at")):
            return "past or undated"
        if not may_replace_by_speaker(old["text"], self._who(database, old["id"]), fact["text"].strip(), [speakers(source["text"], end, self.managers)]):
            return "speaker"
        same_topic = bool(topic) and topic == normalize_topic(old["topic"])
        happened = happened_order(fact.get("occurred_at"), old["occurred_at"])
        said = self._said_later(database, old, source_id, source["text"], source["processed"], end)
        return None if is_later(happened, said, same_topic) else "older" if happened == -1 or said is False else "time unclear"

    @staticmethod
    def _current(database, fact_id, scope_id, project_id):
        return database.execute(f"SELECT * FROM facts f WHERE f.scope_id = ? AND f.project_id IS ? AND f.id = ? AND {CURRENT}",
                                (scope_id, project_id, fact_id)).fetchone()

    def replaceable(self, source_id, facts, end=None):
        """(index, old fact) for each proposed replacement in a private source's facts that its times allow. The others get noted what stopped them."""
        found = []
        with self.connect() as database:
            source = database.execute("SELECT text, scope_id, project_id, processed FROM sources WHERE id = ?", (source_id,)).fetchone()
            for index, fact in enumerate(facts if source else []):
                if not isinstance(fact, dict) or not isinstance(fact.get("text"), str) or not isinstance(fact.get("supersedes"), str):
                    continue
                old, stopped = self._current(database, fact["supersedes"], source["scope_id"], source["project_id"]), "gone or the same"
                if old and old["kind"] not in ("problem", "fix") and old["text"].lower() != redact(fact["text"].strip()).lower():
                    topic = self._redirect(database, normalize_topic(fact.get("topic")), source["scope_id"])
                    stopped = self._stopped_by(database, source_id, source, fact, topic, old, end)
                if stopped:
                    fact["stopped"] = stopped
                else:
                    found.append((index, dict(old)))
        return found

    @staticmethod
    def _stated_after(database, fact_id, source_id, said):
        """A source that stated the fact in a session begun after the time `said`, or that is the owner's later correction."""
        for row in database.execute("SELECT s.id, s.agent, s.recorded_at FROM fact_sources fs JOIN sources s ON s.id = fs.source_id "
                                    f"WHERE fs.fact_id = ? AND s.id != ? AND {SAYS_IT} ORDER BY s.recorded_at DESC", (fact_id, source_id)).fetchall():
            stated = moment(row["recorded_at"])
            if not stated or stated <= said:
                continue  # it arrived before that time, so it cannot have begun after it: no need to load its text
            if row["agent"] != "owner":
                text = database.execute("SELECT text FROM sources WHERE id = ?", (row["id"],)).fetchone()["text"]
                stated = (session_times(text) or (None,))[0]
            if stated and stated > said:
                return row["id"]
        return None

    @staticmethod
    def _said_by_a_text(database, fact_id):
        """Whether any text says the fact itself, in any copy of it, instead of the model putting it together."""
        return database.execute(
            "SELECT 1 FROM facts f JOIN facts same ON same.scope_id = f.scope_id AND same.project_id IS f.project_id AND same.text = f.text COLLATE NOCASE "
            f"JOIN fact_sources fs ON fs.fact_id = same.id WHERE f.id = ? AND {SAYS_IT}", (fact_id,)).fetchone() is not None

    def _newer_facts(self, database, source_id, source, fact, end, named=None):
        """(newer fact, the later session that stated it) for facts that may have replaced this one already: the current ones of
        the same topic, and under any topic the fact `named` that the model took this one to replace, not knowing which is older.
        For each of them it is the fact in its history that this one comes directly before."""
        text, said = redact(fact["text"].strip()), session_times(source["text"], source["processed"], end)
        topic = self._redirect(database, normalize_topic(fact.get("topic")), source["scope_id"])
        if not said or fact.get("kind") in ("problem", "fix"):
            return
        if database.execute(f"SELECT 1 FROM facts f WHERE f.scope_id = ? AND f.project_id IS ? AND f.text = ? COLLATE NOCASE "
                            f"AND ({CURRENT} OR f.id IN (SELECT fact_id FROM restored_facts))", (source["scope_id"], source["project_id"], text)).fetchone():
            return  # stored already, under any topic, also when the owner restored it
        rows = database.execute(f"SELECT * FROM facts f WHERE f.scope_id = ? AND f.project_id IS ? AND (f.topic = ? OR f.id = ?) AND f.kind NOT IN ('problem', 'fix') "
                                f"AND {CURRENT} ORDER BY f.id IS ? DESC, f.recorded_at DESC",
                                (source["scope_id"], source["project_id"], topic, named, named)).fetchall()
        if self._replaced_before(database, source_id, source, text, end):
            return  # known to be old
        for row in rows:
            while row:
                if not self._said_by_a_text(database, row["id"]):
                    break  # it may be wrong, so it hides nothing
                stated = None if may_be_past(row["text"], row["occurred_at"]) else self._stated_after(database, row["id"], source_id, said[1])
                if not stated or happened_order(row["occurred_at"], fact.get("occurred_at")) == -1:
                    break  # not certainly later, so the place is unclear: keep both
                # The owner's rule stays, whatever an agent said later, also in words the owner used before that rule.
                # The owner may have ended it themself before that.
                allowed = may_replace_by_speaker(text, [speakers(source["text"], end, self.managers)], row["text"], self._who(database, row["id"], source_id, said[1]))
                first, replaced = self._first_copy(database, row["id"])
                if not allowed and not replaced:
                    break
                if allowed and (not replaced or self._said_later(database, {"id": replaced}, source_id, source["text"], source["processed"], end) is True):
                    yield row, stated
                    break
                if database.execute("SELECT 1 FROM facts f JOIN sources s ON s.id = f.source_id WHERE f.id = ? AND s.agent = 'owner'", (first,)).fetchone():
                    break  # the owner corrected what comes next: it was wrong, so it says nothing about other facts
                row = database.execute("SELECT * FROM facts WHERE id = ? AND kind NOT IN ('problem', 'fix')", (replaced,)).fetchone()

    def mark_put_together(self, facts, said, known):
        """Mark the private facts that hold details of a `known` fact which the text `said` does not have, and let them replace nothing."""
        with self.connect() as database:
            limit = max(RARE, RARE_SHARE * database.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0])

            def is_rare(word):
                return database.execute("SELECT COUNT(*) FROM facts_fts WHERE facts_fts MATCH ? AND scope_id = ?", (f'text:"{word}"', DEFAULT_SCOPE)).fetchone()[0] <= limit

            for fact in facts if isinstance(facts, list) else []:
                if not isinstance(fact, dict) or not isinstance(fact.get("text"), str):
                    continue
                # An update keeps the words of the fact it is about; that is no sign of a mistake. A repeat is judged like any other fact.
                topic = self._redirect(database, normalize_topic(fact["topic"]), DEFAULT_SCOPE) if isinstance(fact.get("topic"), str) else None
                updated = next((other["text"] for other in known if topic and other["id"] == fact.get("supersedes") and normalize_topic(other["topic"]) == topic), "")
                if from_known(fact["text"], said, [other["text"] for other in known], is_rare, updated):
                    if fact.get("supersedes"):
                        fact["stopped"] = "put together"
                    fact.update(supersedes=None, put_together=True)

    def outdated(self, source_id, facts, end=None, limit=3):
        """(index, newer fact) for up to `limit` newer facts that may have replaced each fact of a private text read late."""
        found = []
        with self.connect() as database:
            source = database.execute("SELECT text, scope_id, project_id, processed FROM sources WHERE id = ?", (source_id,)).fetchone()
            for index, fact in enumerate(facts if source else []):
                if isinstance(fact, dict) and isinstance(fact.get("text"), str):
                    named = fact["supersedes"] if isinstance(fact.get("supersedes"), str) else None
                    found += [(index, dict(newer)) for newer, _ in itertools.islice(self._newer_facts(database, source_id, source, fact, end, named), limit)]
        return found

    def count_check(self, pairs, approved, seconds, error):
        with self.connect() as database:
            database.execute("INSERT INTO replacement_checks VALUES (?, ?, ?, ?, ?)", (timestamp(), pairs, approved, round(seconds, 2), error))

    @staticmethod
    def _first_copy(database, stored_id):
        """The oldest copy of a stored statement, the one that can replace another fact, and the other fact it already replaced or None."""
        first = database.execute("SELECT id, text, supersedes FROM facts WHERE id = ?", (stored_id,)).fetchone()
        while first["supersedes"]:  # back through copies of the same statement with older dates
            before = database.execute("SELECT id, text, supersedes FROM facts WHERE id = ?", (first["supersedes"],)).fetchone()
            if before["text"].lower() != first["text"].lower():
                break
            first = before
        return first["id"], first["supersedes"]

    def _link_stored(self, database, stored_id, old_id):
        """Let a fact that is already stored replace `old_id`. None when it already replaced another one."""
        first, replaced = self._first_copy(database, stored_id)
        if replaced:
            return None
        database.execute("UPDATE facts SET supersedes = ? WHERE id = ?", (old_id, first))
        return first

    def _link_late(self, database, stored_id, late_id):
        """Let a stored fact replace one that was read late. What it replaced so far becomes what the late one replaced,
        with the same reason and the same session behind it. None when the late one replaced something else itself."""
        first, replaced = self._first_copy(database, stored_id)
        if replaced:
            if database.execute("SELECT supersedes FROM facts WHERE id = ?", (late_id,)).fetchone()["supersedes"]:
                return None
            database.execute("UPDATE facts SET supersedes = ? WHERE id = ?", (replaced, late_id))
            for table in ("replacements", "replacement_sources"):
                database.execute(f"UPDATE {table} SET fact_id = ? WHERE fact_id = ?", (late_id, first))
        database.execute("UPDATE facts SET supersedes = ? WHERE id = ?", (late_id, first))
        return first

    @staticmethod
    def _note_replacement(database, fact_id, old_id, reason, source_id):
        database.execute("INSERT INTO replacements VALUES (?, ?, ?, ?)", (fact_id, old_id, redact(reason) if reason else None, timestamp()))
        database.execute("INSERT OR REPLACE INTO replacement_sources VALUES (?, ?, ?)", (fact_id, old_id, source_id))

    @staticmethod
    def _take_back_replacements(database, source_id):
        """Forget the replacements that a source led to, before it is deleted.

        The old fact becomes current again, unless something else has replaced the new fact since."""
        for row in database.execute("SELECT r.fact_id FROM replacements r JOIN replacement_sources rs ON rs.fact_id = r.fact_id AND rs.old_id = r.old_id "
                                    "WHERE rs.source_id = ? ORDER BY r.rowid DESC", (source_id,)).fetchall():
            database.execute("DELETE FROM replacements WHERE fact_id = ?", (row["fact_id"],))
            database.execute("DELETE FROM replacement_sources WHERE fact_id = ?", (row["fact_id"],))
            last = row["fact_id"]
            while last:  # forward through newer copies of the same statement
                fact, last = last, None
                following = database.execute("SELECT child.id, child.text = f.text COLLATE NOCASE AS same FROM facts child JOIN facts f ON f.id = child.supersedes "
                                             "WHERE f.id = ?", (fact,)).fetchone()
                if following and following["same"]:
                    last = following["id"]
            if not following:
                database.execute("UPDATE facts SET supersedes = NULL WHERE id = ?", (row["fact_id"],))

    @staticmethod
    def _said_last(database, fact_id):
        """When a private statement was last made, by any session or by the owner, in any copy of it. None when a time is missing."""
        rows = database.execute("SELECT s.agent, s.text, s.recorded_at FROM facts f JOIN facts same ON same.scope_id = f.scope_id AND same.project_id IS f.project_id "
                                "AND same.text = f.text COLLATE NOCASE JOIN fact_sources fs ON fs.fact_id = same.id JOIN sources s ON s.id = fs.source_id "
                                "WHERE f.id = ?", (fact_id,)).fetchall()
        times = [moment(row["recorded_at"]) if row["agent"] == "owner" else (session_times(row["text"]) or (None, None))[1] for row in rows]
        return max(times) if times and all(times) else None

    def _take_back_if_older(self, database, fact_id):
        """After a session was deleted: a fact that is now only stated before the one it replaced no longer replaces it."""
        first, replaced = self._first_copy(database, fact_id)
        said, before = (self._said_last(database, first), self._said_last(database, replaced)) if replaced else (None, None)
        if said and before and before > said:
            database.execute("UPDATE facts SET supersedes = NULL WHERE id = ?", (first,))
            for table in ("replacements", "replacement_sources"):
                database.execute(f"DELETE FROM {table} WHERE fact_id = ?", (first,))

    @staticmethod
    def _keep_shown(database, fact):
        """After the restored `fact` was deleted: when every other copy of the statement is replaced, make the newest current."""
        copies = database.execute(
            "SELECT child.id AS next, child.text = f.text COLLATE NOCASE AS same FROM facts f LEFT JOIN facts child ON child.supersedes = f.id "
            "WHERE f.scope_id = ? AND f.project_id IS ? AND f.text = ? COLLATE NOCASE ORDER BY f.recorded_at DESC",
            (fact["scope_id"], fact["project_id"], fact["text"])).fetchall()
        hidden_by = [copy["next"] for copy in copies if copy["next"] and not copy["same"]]
        if hidden_by and all(copy["next"] for copy in copies):
            database.execute("UPDATE facts SET supersedes = NULL WHERE id = ?", (hidden_by[0],))
            for table in ("replacements", "replacement_sources"):
                database.execute(f"DELETE FROM {table} WHERE fact_id = ?", (hidden_by[0],))

    @staticmethod
    def _hand_on_reason(database, fact_id, replaced):
        """Before a fact is deleted: whatever follows it now follows what it had replaced, and keeps a reason for that."""
        for child in database.execute("SELECT id FROM facts WHERE supersedes = ?", (fact_id,)).fetchall():
            own = database.execute("SELECT 1 FROM replacements WHERE fact_id = ? AND old_id = ?", (child["id"], fact_id)).fetchone()
            for table in ("replacements", "replacement_sources"):
                if own and replaced:
                    database.execute(f"UPDATE {table} SET old_id = ? WHERE fact_id = ?", (replaced, child["id"]))
                elif not own:  # a newer copy of the same statement
                    database.execute(f"DELETE FROM {table} WHERE fact_id = ?", (child["id"],))
                    database.execute(f"UPDATE {table} SET fact_id = ? WHERE fact_id = ? AND old_id IS ?", (child["id"], fact_id, replaced))

    def _replaced_before(self, database, source_id, source, text, end):
        """The replaced fact with this very text, when this piece was said before what replaced it: old news, not a change back."""
        rows = database.execute(
            "SELECT f.id, child.id AS next FROM facts f JOIN facts child ON child.supersedes = f.id AND child.scope_id = f.scope_id "
            "WHERE f.scope_id = ? AND f.project_id IS ? AND f.text = ? COLLATE NOCASE", (source["scope_id"], source["project_id"], text)).fetchall()
        for row in rows:
            if self._said_later(database, {"id": row["next"]}, source_id, source["text"], source["processed"], end) is False:
                return row["id"]
        return None

    def undo_replacement(self, fact_id):
        """Make the fact that `fact_id` replaced current again, beside it, and keep it from being replaced
        automatically. Returns the older fact's id."""
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT f.supersedes, f.text, old.text AS old_text, s.agent FROM facts f JOIN facts old ON old.id = f.supersedes "
                "JOIN sources s ON s.id = f.source_id WHERE f.id = ? AND f.scope_id = ?", (fact_id, DEFAULT_SCOPE)).fetchone()
            if not row:
                raise ValueError("this fact did not replace another one")
            if row["agent"] in ("owner", RECORD_AGENT):
                raise ValueError("this was a correction; correct the fact again instead")
            if row["text"].lower() == row["old_text"].lower():
                raise ValueError("both facts say the same")
            database.execute("UPDATE facts SET supersedes = NULL WHERE id = ?", (fact_id,))
            database.execute("DELETE FROM replacements WHERE fact_id = ?", (fact_id,))
            database.execute("INSERT OR IGNORE INTO restored_facts VALUES (?, ?)", (row["supersedes"], timestamp()))
            # An unclear session may have brought the same statement back already: make them versions of one fact.
            copy = database.execute(f"SELECT f.id FROM facts f JOIN facts old ON old.id = ? WHERE f.scope_id = old.scope_id AND f.project_id IS old.project_id "
                                    f"AND f.id != old.id AND f.text = old.text COLLATE NOCASE AND f.kind NOT IN ('problem', 'fix') AND {CURRENT}", (row["supersedes"],)).fetchone()
            restored = row["supersedes"]
            if copy and not self._link_stored(database, restored, copy["id"]) and self._link_stored(database, copy["id"], restored):
                restored = copy["id"]
            self._sync_index(database)
            return restored

    def apply(self, source_id, facts, processed=None, scope_id=None, reasons=None, replaced_by=None):
        """Store facts for a source and finish it.

        `reasons` holds, for each fact, why the replacement it proposes was confirmed. Without a
        reason a private fact can only replace one with the same topic.

        `replaced_by` maps the index of a private fact to (id of a newer fact, reason): what a text
        read late says was confirmed to be out of date, so it is stored as already replaced.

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
            source = database.execute("SELECT status, text, scope_id, author_id, project_id, processed, recorded_at FROM sources WHERE id = ?", (source_id,)).fetchone()
            if source is None:
                raise ValueError("unknown source")
            source_scope = source["scope_id"]
            if scope_id is not None and require_scope(scope_id) != source_scope:
                raise ValueError("source is not in scope")
            if source["status"] == "done":
                return
            company, author = source_scope == "company", source["author_id"]
            members = self._members(database) if company else []
            in_text = "FROM facts f JOIN fact_sources fs ON fs.fact_id = f.id WHERE fs.source_id = ? AND f.text = ? COLLATE NOCASE"
            said_before = {index for index, fact in enumerate(facts) if fact.get("put_together") and database.execute(  # by an earlier piece
                f"SELECT 1 {in_text} AND {SAYS_IT}", (source_id, redact(fact["text"].strip()))).fetchone()}
            said_at, newer = None if company else self._said_at(source, processed), {}
            for index, fact in enumerate(facts):
                content = redact(fact["text"].strip())
                named = redact(fact["topic"]) if isinstance(fact.get("topic"), str) else None
                topic = claim_topic(named, fact.get("subject"), author, members) if company else normalize_topic(named)
                topic = self._redirect(database, topic, source_scope)
                topic_where, values = "", [source_scope, source["project_id"]]
                if company:
                    topic_where = "AND f.topic IS ?"
                    values.append(topic)
                    if claim_subject(topic, author, members):
                        # Another member saying the same personal thing is a separate claim, not evidence.
                        topic_where += " AND f.author_id = ?"
                        values.append(author)
                values.append(content)
                existing = database.execute(
                    f"SELECT id, occurred_at, topic, kind, status FROM facts f WHERE f.scope_id = ? AND f.project_id IS ? {topic_where} AND f.text = ? COLLATE NOCASE "
                    "AND NOT EXISTS (SELECT 1 FROM facts child WHERE child.scope_id = f.scope_id AND child.supersedes = f.id)",
                    values,
                ).fetchone()
                new_time = event_time(fact.get("occurred_at"))
                predecessor_id = fact.get("supersedes")
                predecessor = self._current(database, predecessor_id, source_scope, source["project_id"]) if predecessor_id else None
                if predecessor and company and not may_replace(author, predecessor, members):
                    predecessor = None
                reason = reasons[index] if reasons else None
                # Stored keys may predate normalization, so compare normalized forms.
                same_topic = bool(predecessor and topic) and topic == normalize_topic(predecessor["topic"])
                if not predecessor or not (same_topic or (reason and not company)):
                    predecessor_id = None
                elif company:
                    old_time = event_time(predecessor["occurred_at"])
                    if not new_time or not old_time or new_time <= old_time:
                        predecessor_id = None
                elif not self._may_replace(database, source_id, source, fact, topic, predecessor, processed):
                    predecessor_id = None
                if index in (replaced_by or {}) and not company:  # looked up again: things may have changed during the request
                    wanted, why = replaced_by[index]
                    newer.update({index: (row["id"], stated, why) for row, stated in self._newer_facts(database, source_id, source, fact, processed, wanted) if row["id"] == wanted})
                kind, status = fact.get("kind") or "fact", fact.get("status")
                if predecessor and predecessor["kind"] in ("problem", "fix"):
                    predecessor_id = None  # extraction never replaces these; people correct or resolve them
                replacing_id = predecessor_id  # the fact that needs a reason in `replacements`; unlike an older copy of the same statement
                if existing and not company:
                    # The statement is already stored: link that fact, so it is not current twice. If it cannot be linked, keep both.
                    if replacing_id and replacing_id != existing["id"] and existing["kind"] not in ("problem", "fix"):
                        linked = self._link_stored(database, existing["id"], replacing_id)
                        if linked:
                            self._note_replacement(database, linked, replacing_id, reason, source_id)
                    predecessor_id = replacing_id = None
                if not existing and not company:
                    past = self._replaced_before(database, source_id, source, content, processed)
                    if past:
                        database.execute("INSERT OR IGNORE INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (source_scope, past, source_id))
                        continue
                if existing:
                    existing_time = event_time(existing["occurred_at"])
                    if not new_time or (existing_time and new_time <= existing_time):
                        database.execute("INSERT OR IGNORE INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (source_scope, existing["id"], source_id))
                        continue
                if existing and existing["kind"] in ("problem", "fix"):
                    kind, status = existing["kind"], existing["status"]
                if existing and not predecessor_id:
                    # The same statement restated with a newer date replaces the older copy.
                    predecessor_id = existing["id"]
                    topic = topic or existing["topic"]
                fact_id = uuid.uuid4().hex
                database.execute(
                    "INSERT INTO facts(id, scope_id, text, occurred_at, recorded_at, source_id, supersedes, topic, author_id, project_id, kind, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        fact_id,
                        source_scope,
                        content,
                        fact.get("occurred_at"),
                        # Newest first means said last, not read last. The microseconds keep the order within one text.
                        (said_at + timedelta(microseconds=source["processed"] + index)).isoformat() if said_at else timestamp(),
                        source_id,
                        predecessor_id,
                        topic,
                        source["author_id"],
                        source["project_id"],
                        kind,
                        status,
                    ),
                )
                database.execute("INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (source_scope, fact_id, source_id))
                if replacing_id:
                    self._note_replacement(database, fact_id, replacing_id, reason, source_id)
                if index in newer:
                    replacing, stated, why = newer[index]
                    linked = self._link_late(database, replacing, fact_id)
                    if linked:  # taken back when the later session is deleted
                        self._note_replacement(database, linked, fact_id, why, stated)
            for index, fact in enumerate([] if company else facts):
                for row in database.execute(f"SELECT f.id {in_text}", (source_id, redact(fact["text"].strip()))).fetchall():
                    if fact.get("put_together") and index not in said_before:
                        database.execute("INSERT OR IGNORE INTO put_together VALUES (?, ?, ?)", (row["id"], source_id, timestamp()))
                    else:
                        database.execute("DELETE FROM put_together WHERE fact_id = ? AND source_id = ?", (row["id"], source_id))
            size = len(source["text"])  # not SQL length(), which stops at a NUL character
            self._sync_index(database)
            finished = processed is None or processed >= size
            database.execute("UPDATE sources SET status = ?, error = NULL, processed = ?, attempts = 0, retry_at = NULL WHERE id = ?",
                             ("done" if finished else "pending", size if finished else processed, source_id))

    def history(self, scope_id=DEFAULT_SCOPE):
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            rows = database.execute(
                "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE scope_id = f.scope_id AND fact_id = f.id) AS source_ids, "
                "(SELECT reason FROM replacements WHERE fact_id = f.id) AS replaced_because, "
                "(SELECT old_text FROM reworded_facts WHERE fact_id = f.id ORDER BY rowid LIMIT 1) AS text_before "
                "FROM facts f JOIN sources s ON s.id = f.source_id WHERE f.scope_id = ? ORDER BY f.recorded_at DESC",
                (scope_id,),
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

    def facts_without_vectors(self, model, limit, scope_id=DEFAULT_SCOPE):
        """What a cleanup reworded first, because it was in the index before, then what was stored last."""
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            rows = database.execute(
                f"SELECT id, text, topic FROM facts f WHERE f.scope_id = ? AND {CURRENT} AND NOT EXISTS "
                "(SELECT 1 FROM fact_vectors v WHERE v.fact_id = f.id AND v.model = ?) "
                "ORDER BY EXISTS (SELECT 1 FROM reworded_facts r WHERE r.fact_id = f.id) DESC, f.rowid DESC LIMIT ?",
                (scope_id, model, limit),
            )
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

    def vector_state(self, scope_id=DEFAULT_SCOPE):
        """Changes whenever the stored vectors for the embedder's model change."""
        scope_id = require_scope(scope_id)
        model = self.embedder.model if self.embedder else None
        with self.connect() as database:
            count, top = database.execute(
                "SELECT COUNT(*), MAX(v.rowid) FROM fact_vectors v JOIN facts f ON f.id = v.fact_id WHERE v.model = ? AND f.scope_id = ?",
                (model, scope_id),
            ).fetchone()
        return (count, top, self._vector_version, model, scope_id)

    def vectors_for(self, model, scope_id=DEFAULT_SCOPE):
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            return [(row[0], row[1]) for row in database.execute(
                f"SELECT v.fact_id, v.vector FROM fact_vectors v JOIN facts f ON f.id = v.fact_id WHERE v.model = ? AND f.scope_id = ? AND {CURRENT}",
                (model, scope_id))]

    def _sync_index(self, database):
        """Make the keyword index hold exactly the current facts.

        Comparing id sets after each write covers every way a fact stops or starts being
        current: supersession, correction, and deletion relinking a predecessor.
        """
        current = {row[0]: row for row in database.execute(f"SELECT id, scope_id, text, topic FROM facts f WHERE {CURRENT}")}
        rows = database.execute("SELECT rowid, fact_id, scope_id, topic FROM facts_fts").fetchall()
        rowids, indexed = {row[1]: row[0] for row in rows}, {row[1]: (row[2], row[3]) for row in rows}
        removed, added = indexed.keys() - current.keys(), current.keys() - indexed.keys()
        # By rowid: fact_id is UNINDEXED, so deleting by it would scan the whole table each time.
        database.executemany("DELETE FROM facts_fts WHERE rowid = ?", [(rowids[fact_id],) for fact_id in removed])
        database.executemany("INSERT INTO facts_fts(fact_id, scope_id, text, topic) VALUES (?, ?, ?, ?)", [tuple(current[fact_id]) for fact_id in added])
        # Any fact entering or leaving the current set changes what its entity's summary should say.
        changed = [indexed[fact_id][1] for fact_id in removed] + [current[fact_id][3] for fact_id in added]
        keys = self._ensure_entities(database, changed)
        database.executemany("UPDATE entities SET dirty = 1 WHERE key = ?", [(key,) for key in keys])
        stale = database.execute(f"DELETE FROM fact_vectors WHERE fact_id NOT IN (SELECT id FROM facts f WHERE {CURRENT})").rowcount
        if stale:
            self._vector_version = next(self._versions)

    def keyword_ranked(self, query, limit=50, scope_id=DEFAULT_SCOPE, project_id=None):
        """Ids of current facts matching any word of the query, best BM25 first."""
        scope_id = require_scope(scope_id)
        expression = match_expression(query)
        if not expression:
            return []
        if scope_id == DEFAULT_SCOPE and project_id is None:
            with self.connect() as database:
                return [row[0] for row in database.execute(
                    "SELECT fact_id FROM facts_fts WHERE facts_fts MATCH ? AND scope_id = ? ORDER BY bm25(facts_fts) LIMIT ?",
                    (expression, scope_id, limit),
                )]
        terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)[:24]
        project_where = "AND f.project_id IS ?" if project_id is not None else ""
        project_values = [project_id] if project_id is not None else []
        with self.connect() as database:
            rows = database.execute(
                f"SELECT id, text, topic, recorded_at FROM facts f WHERE f.scope_id = ? {project_where} AND {CURRENT} ORDER BY f.recorded_at DESC",
                (scope_id, *project_values),
            ).fetchall()
        wanted = {keyword_key(term) for term in terms}
        scored = []
        for row in rows:
            words = {keyword_key(word) for word in re.findall(r"\w+", f"{row['text']} {row['topic'] or ''}".lower(), flags=re.UNICODE)}
            score = len(wanted & words)
            if score:
                scored.append((row["id"], score, row["recorded_at"]))
        scored.sort(key=lambda item: (item[1], item[2]), reverse=True)
        return [fact_id for fact_id, _, _ in scored[:limit]]

    def _facts_by_id(self, ids, scope_id=DEFAULT_SCOPE):
        scope_id = require_scope(scope_id)
        if not ids:
            return {}
        with self.connect() as database:
            rows = database.execute(
                f"{FACT_SELECT} WHERE f.scope_id = ? AND f.id IN ({','.join('?' * len(ids))}) AND {CURRENT}",
                [scope_id, *ids],
            ).fetchall()
        return {row["id"]: self.fact_dict(row) for row in rows}

    def current_fact(self, fact_id, scope_id=DEFAULT_SCOPE):
        return self._facts_by_id([fact_id], scope_id=scope_id).get(fact_id)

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
    def _redirect(database, topic, scope_id=DEFAULT_SCOPE):
        """Rewrite a topic whose entity was merged into another."""
        key = entity_key(topic)
        if not key or key == "owner" or scope_id != DEFAULT_SCOPE:
            return topic
        row = database.execute("SELECT to_key FROM entity_redirects WHERE from_key = ?", (key,)).fetchone()
        return row[0] + topic[len(key):] if row else topic

    @staticmethod
    def _entity_row(row, fact_count, include_summary=True):
        entity = dict(row)
        entity["aliases"] = json.loads(entity["aliases"])
        entity["summary_fact_ids"] = json.loads(entity["summary_fact_ids"]) if include_summary and entity["summary_fact_ids"] else []
        if not include_summary:
            entity["aliases"] = [entity["name"]]
            entity["summary"] = None
            entity["summarized_at"] = None
        entity["fact_count"] = fact_count
        return entity

    def _fact_counts(self, database, scope_id=DEFAULT_SCOPE, records=True):
        scope_id = require_scope(scope_id)
        counts, hide = {}, "" if records else f" AND NOT ({RECORD})"
        for (topic,) in database.execute(f"SELECT topic FROM facts f WHERE f.scope_id = ? AND topic IS NOT NULL AND {CURRENT}{hide}", (scope_id,)):
            key = entity_key(topic)
            if key:
                counts[key] = counts.get(key, 0) + 1
        return counts

    def entities(self, scope_id=DEFAULT_SCOPE, records=True):
        """Entities that have current facts, largest first. Without `records`, those are not counted."""
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            counts = self._fact_counts(database, scope_id, records)
            rows = database.execute("SELECT * FROM entities").fetchall()
        include_summary = scope_id == DEFAULT_SCOPE
        listed = [self._entity_row(row, counts.get(row["key"], 0), include_summary=include_summary) for row in rows if counts.get(row["key"])]
        return sorted(listed, key=lambda entity: (-entity["fact_count"], entity["key"]))

    def resolve_entity(self, name, scope_id=DEFAULT_SCOPE, records=True):
        """The entity key for a key, name, alias or repo name (following merges), or None."""
        scope_id = require_scope(scope_id)
        raw = (name or "").strip().lower()
        with self.connect() as database:
            counts = self._fact_counts(database, scope_id, records)
            if raw.count(":") == 1 and "/" not in raw:
                if scope_id != DEFAULT_SCOPE:
                    return raw if counts.get(raw) and database.execute("SELECT 1 FROM entities WHERE key = ?", (raw,)).fetchone() else None
                redirect = database.execute("SELECT to_key FROM entity_redirects WHERE from_key = ?", (raw,)).fetchone()
                key = redirect[0] if redirect else raw
                return key if counts.get(key) and database.execute("SELECT 1 FROM entities WHERE key = ?", (key,)).fetchone() else None
            if raw == "owner":
                return "owner" if counts.get("owner") else None
            wanted = normalize_name(raw)
            if not wanted:
                return None
            matches = [row["key"] for row in database.execute("SELECT key, name, aliases FROM entities")
                       if counts.get(row["key"]) and (wanted == row["name"] or (scope_id == DEFAULT_SCOPE and wanted in json.loads(row["aliases"])))]
            if not matches:
                if scope_id != DEFAULT_SCOPE:
                    return None
                redirect = database.execute("SELECT to_key FROM entity_redirects WHERE substr(from_key, instr(from_key, ':') + 1) = ?",
                                            (wanted,)).fetchone()
                return redirect[0] if redirect and counts.get(redirect[0]) else None
        # A repo name most likely means the project; otherwise the entity with the most facts.
        return min(matches, key=lambda key: (not key.startswith("project:"), -counts.get(key, 0), key))

    def facts_for_entity(self, key, scope_id=DEFAULT_SCOPE):
        """Current facts whose topic belongs to exactly this key, newest first."""
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            rows = database.execute(f"{FACT_SELECT} WHERE f.scope_id = ? AND {CURRENT} AND f.topic IS NOT NULL ORDER BY f.recorded_at DESC", (scope_id,)).fetchall()
        return [self.fact_dict(fact) for fact in rows if entity_key(fact["topic"]) == key]

    def entity(self, key, with_facts=True, scope_id=DEFAULT_SCOPE, records=True):
        """An entity with its current facts, newest first; follows merges. None if unknown.
        Without facts, `fact_count` is None and nothing but the entity row is read.
        Without `records`, an entity that has only those is unknown."""
        scope_id = require_scope(scope_id)
        key = self.resolve_entity(key, scope_id=scope_id, records=records)
        if not key:
            return None
        with self.connect() as database:
            row = database.execute("SELECT * FROM entities WHERE key = ?", (key,)).fetchone()
            count = self._fact_counts(database, scope_id, records).get(key, 0)
        if not row:
            return None
        if not with_facts:
            if not count:
                return None
            return self._entity_row(row, None, include_summary=scope_id == DEFAULT_SCOPE)
        facts = [fact for fact in self.facts_for_entity(key, scope_id=scope_id) if records or not is_record(fact)]
        return dict(self._entity_row(row, len(facts), include_summary=scope_id == DEFAULT_SCOPE), facts=facts)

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
            moved = [row[0] for row in database.execute(
                "SELECT id FROM facts WHERE scope_id = ? AND substr(topic, 1, ?) = ?",
                (DEFAULT_SCOPE, len(prefix), prefix),
            )]
            database.execute("UPDATE facts SET topic = ? || substr(topic, ?) WHERE scope_id = ? AND substr(topic, 1, ?) = ?",
                             (to_key, len(from_key) + 1, DEFAULT_SCOPE, len(prefix), prefix))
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
        """Due dirty private entities, most facts first, marked clean so later changes mark them dirty again."""
        now = timestamp()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            counts = self._fact_counts(database, DEFAULT_SCOPE)
            rows = database.execute("SELECT * FROM entities WHERE dirty = 1 AND (retry_at IS NULL OR retry_at <= ?)", (now,)).fetchall()
            chosen = sorted([row for row in rows if counts.get(row["key"])], key=lambda row: (-counts.get(row["key"], 0), row["key"]))[:limit]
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

    def _entity_ranked(self, query, limit, scope_id=DEFAULT_SCOPE, project_id=None):
        """Current facts of entities the query names (by name or alias), newest first. The owner never counts as named."""
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            keys = {row["key"] for row in database.execute("SELECT key, name, aliases FROM entities WHERE key != 'owner'")
                    if any(named_in(query, name) for name in ([row["name"], *json.loads(row["aliases"])] if scope_id == DEFAULT_SCOPE else [row["name"]]))}
            if not keys:
                return []
            prefixes = [f"{key}:" for key in keys]
            clause = " OR ".join("substr(f.topic, 1, ?) = ?" for _ in prefixes)
            values = [part for prefix in prefixes for part in (len(prefix), prefix)]
            project_where = "AND f.project_id IS ?" if project_id is not None else ""
            project_values = [project_id] if project_id is not None else []
            return [row[0] for row in database.execute(
                f"SELECT id FROM facts f WHERE f.scope_id = ? {project_where} AND ({clause}) AND {CURRENT} ORDER BY f.recorded_at DESC LIMIT ?",
                (scope_id, *project_values, *values, limit))]

    def recall(self, query="", limit=20, since=None, until=None, entity=None, mode="auto", scope_id=DEFAULT_SCOPE, project_id=None, records=True):
        """Current facts for a query, best first, each with a `score`.

        Rankings from BM25, embeddings (when an embedder is attached and answers within a
        second) and entities the query names are fused by RRF. `since`/`until` keep facts whose
        event date falls in the window (undated facts are dropped only when a window is given);
        `entity` keeps only that entity's facts; without `records`, problem and fix records are
        left out, and with them they take at most half the places a query's other facts could
        fill. Sets `last_recall_mode`.
        """
        if mode not in RECALL_MODES:
            raise ValueError("mode must be auto, keyword or hybrid")
        scope_id = require_scope(scope_id)
        limit = max(1, min(int(limit), 100))
        try:
            start, end = event_time(since or None), event_time(until or None)
        except ValueError as error:
            raise ValueError("since and until must be ISO dates or timestamps") from error
        entity = (entity or "").strip().lower() or None
        if entity:
            entity = self.resolve_entity(entity, scope_id=scope_id, records=records) or entity
        filtered = bool(start or end or entity)

        def keep(fact):
            if not records and is_record(fact):
                return False
            if project_id is not None and fact["project_id"] != project_id:
                return False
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
            if project_id is not None:
                where += " AND f.project_id IS ?"
                values.append(project_id)
            if not records:
                where += f" AND NOT ({RECORD})"
            # Without a window (or a bare-name entity) the newest `limit` rows are the answer.
            bounded = not windowed and (not entity or prefix)
            with self.connect() as database:
                sql = f"{FACT_SELECT} WHERE f.scope_id = ? AND {CURRENT}{where} ORDER BY f.recorded_at DESC" + (" LIMIT ?" if bounded else "")
                rows = database.execute(sql, [scope_id, *values] + ([limit] if bounded else [])).fetchall()
            recent = [dict(self.fact_dict(row), score=0.0) for row in rows]
            return [fact for fact in recent if keep(fact)][:limit]
        wanted = FILTERED_CANDIDATES if filtered else CANDIDATES
        with self.connect() as database:
            recorded = {row[0] for row in database.execute(f"SELECT f.id FROM facts f WHERE f.scope_id = ? AND {RECORD} AND {CURRENT}", (scope_id,))}
        # Records must not use up the facts' places in a ranking, so look that much deeper and count each kind by itself.
        depth = wanted + len(recorded)

        def first(items, key, facts_kept, records_kept):
            left, kept = {False: facts_kept, True: records_kept}, []
            for item in items:
                kind = key(item) in recorded
                if left[kind] > 0:
                    left[kind] -= 1
                    kept.append(item)
            return kept

        rankings = [self.keyword_ranked(query, depth, scope_id=scope_id, project_id=project_id)]
        provider_allowed = scope_id == DEFAULT_SCOPE or (scope_id == "company" and self.company_provider_approved)
        if self.embedder and mode != "keyword" and provider_allowed:
            try:
                vector = self.embedder([query], timeout=QUERY_EMBED_TIMEOUT)[0]
                vector_ranking = self.vectors.load(self, scope_id=scope_id).search(vector, depth)
                if vector_ranking:
                    rankings.append(vector_ranking)
                    self.last_recall_mode = "hybrid"
            except Exception:
                pass  # embeddings unavailable: keyword results, reported as such
        rankings.append(self._entity_ranked(query, depth, scope_id=scope_id, project_id=project_id))
        if recorded:
            rankings = [first(ranking, lambda fact_id: fact_id, wanted, wanted if records else 0) for ranking in rankings]
        fused = rrf([ranking for ranking in rankings if ranking])
        found = self._facts_by_id([fact_id for fact_id, _ in fused], scope_id=scope_id)
        results = [dict(found[fact_id], score=round(score, 6)) for fact_id, score in fused if fact_id in found]
        results = [fact for fact in results if keep(fact)]
        if recorded and len(results) > limit:
            # Records get half the places, or more only where there are too few facts to fill the rest.
            facts = sum(fact["id"] not in recorded for fact in results)
            results = first(results, lambda fact: fact["id"], limit, max((limit + 1) // 2, limit - facts))
        return results[:limit]

    def recall_legacy(self, query="", limit=20, scope_id=DEFAULT_SCOPE):
        """Word-counting recall as before the keyword index; kept for evaluation."""
        scope_id = require_scope(scope_id)
        terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)[:12]
        limit = max(1, min(int(limit), 100))
        with self.connect() as database:
            rows = database.execute(
                "SELECT f.*, s.agent, s.external_id, (SELECT GROUP_CONCAT(source_id) FROM fact_sources WHERE scope_id = f.scope_id AND fact_id = f.id) AS source_ids "
                "FROM facts f JOIN sources s ON s.id = f.source_id "
                f"WHERE f.scope_id = ? AND {CURRENT} ORDER BY f.recorded_at DESC",
                (scope_id,),
            ).fetchall()
        results = [self.fact_dict(row) for row in rows if not terms or any(term in row["text"].lower() for term in terms)]
        if terms:
            results.sort(key=lambda fact: sum(term in fact["text"].lower() for term in terms), reverse=True)
        return results[:limit]

    def candidates(self, text, limit=40, scope_id=DEFAULT_SCOPE):
        """Current facts most related to a source, so updates can reach older facts.

        Each message proposes its closest facts in turn. Ranked against the text as a whole, long
        facts and common words crowd out the one fact that a single message is about.
        Never records: extraction could repeat one as an ordinary fact, which every agent may read."""
        scope_id = require_scope(scope_id)
        with self.connect() as database:
            rows = database.execute(f"{FACT_SELECT} WHERE f.scope_id = ? AND {CURRENT} ORDER BY f.recorded_at DESC", (scope_id,)).fetchall()
        facts = [fact for fact in map(self.fact_dict, rows) if not is_record(fact)]
        return [facts[index] for index in related(passages(text), [f"{fact['text']} {fact['topic'] or ''}" for fact in facts], limit)]

    def correct(self, fact_id, text, scope_id=DEFAULT_SCOPE, author_id=DEFAULT_USER, client_id=None):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is required")
        scope_id = require_scope(scope_id)
        text = redact(text)
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            old = database.execute(
                f"SELECT f.*, s.agent FROM facts f JOIN sources s ON s.id = f.source_id WHERE f.scope_id = ? AND f.id = ? AND {CURRENT}",
                (scope_id, fact_id),
            ).fetchone()
            if old is None:
                raise ValueError("fact is missing or already superseded")
            if scope_id == "company" and not may_replace(author_id, old, self._members(database)):
                raise NotYourClaim("Cannot correct another member's personal claim")
            source_id = uuid.uuid4().hex
            fact_id = uuid.uuid4().hex
            now = timestamp()
            database.execute(
                "INSERT INTO sources(id, scope_id, agent, external_id, text, digest, recorded_at, status, author_id, client_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'done', ?, ?)",
                (source_id, scope_id, RECORD_AGENT if is_record(old) else "owner", source_id, text.strip(), hashlib.sha256(text.encode()).hexdigest(), now, author_id, client_id),
            )
            database.execute(
                "INSERT INTO facts(id, scope_id, text, occurred_at, recorded_at, source_id, supersedes, topic, author_id, project_id, kind, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (fact_id, scope_id, text.strip(), old["occurred_at"], now, source_id, old["id"], old["topic"], author_id, old["project_id"], old["kind"], old["status"]),
            )
            database.execute("INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (scope_id, fact_id, source_id))
            self._sync_index(database)
            return fact_id

    def delete_source(self, source_id, scope_id=None):
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if scope_id is not None and not database.execute(
                "SELECT 1 FROM sources WHERE id = ? AND scope_id = ?", (source_id, require_scope(scope_id))
            ).fetchone():
                return
            stated = [row["id"] for row in database.execute(
                "SELECT DISTINCT same.id FROM fact_sources fs JOIN facts f ON f.id = fs.fact_id JOIN facts same ON same.scope_id = f.scope_id "
                "AND same.project_id IS f.project_id AND same.text = f.text COLLATE NOCASE WHERE fs.source_id = ? AND f.scope_id = ?", (source_id, DEFAULT_SCOPE))]
            database.execute("DELETE FROM fact_sources WHERE source_id = ?", (source_id,))
            self._take_back_replacements(database, source_id)
            for row in database.execute("SELECT id FROM facts WHERE source_id = ?", (source_id,)).fetchall():
                alternative = database.execute("SELECT source_id FROM fact_sources WHERE fact_id = ? ORDER BY source_id LIMIT 1", (row["id"],)).fetchone()
                if alternative:
                    database.execute("UPDATE facts SET source_id = ? WHERE id = ?", (alternative["source_id"], row["id"]))
                    continue
                # Read the live predecessor: an earlier iteration may have deleted the original one.
                supersedes = database.execute("SELECT supersedes FROM facts WHERE id = ?", (row["id"],)).fetchone()["supersedes"]
                shown = database.execute(f"SELECT f.* FROM facts f JOIN restored_facts r ON r.fact_id = f.id WHERE f.id = ? AND {CURRENT}", (row["id"],)).fetchone()
                self._hand_on_reason(database, row["id"], supersedes)
                database.execute("UPDATE facts SET supersedes = ? WHERE supersedes = ?", (supersedes, row["id"]))
                # What the owner restored stays protected through any other copy of the same statement.
                database.execute("INSERT OR IGNORE INTO restored_facts SELECT other.id, r.restored_at FROM restored_facts r JOIN facts f ON f.id = r.fact_id "
                                 "JOIN facts other ON other.scope_id = f.scope_id AND other.id != f.id AND other.text = f.text COLLATE NOCASE WHERE f.id = ?", (row["id"],))
                database.execute("DELETE FROM facts WHERE id = ?", (row["id"],))
                if shown:
                    self._keep_shown(database, shown)
            for fact_id in stated:
                if database.execute("SELECT 1 FROM facts WHERE id = ?", (fact_id,)).fetchone():
                    self._take_back_if_older(database, fact_id)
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
