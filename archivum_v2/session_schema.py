"""Schema version 5: redacted transcript chunks, author agreements, and problem and fix links.

Every table here starts empty: sources captured earlier are never backfilled. Statements run one
by one inside the caller's transaction, so an interrupted migration leaves nothing behind.
"""

STATEMENTS = (
    # Parent keys for the same-scope foreign keys below. The ID comes first so that ordinary reads,
    # which filter by scope alone, keep the plans (and speed) they had without these indexes.
    "CREATE UNIQUE INDEX IF NOT EXISTS sources_scope_identity ON sources(id, scope_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS facts_scope_identity ON facts(id, scope_id)",
    # One row per source captured with chunks. Filters read this instead of `sources`, whose
    # large text column makes every scan slow.
    """CREATE TABLE IF NOT EXISTS transcript_sources (
        scope_id TEXT NOT NULL, source_id TEXT NOT NULL, author_id TEXT NOT NULL, agent TEXT NOT NULL,
        session_id TEXT, project_id TEXT, repo_id TEXT, branch TEXT, started_at TEXT NOT NULL,
        PRIMARY KEY (scope_id, source_id),
        FOREIGN KEY (source_id, scope_id) REFERENCES sources(id, scope_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS transcript_sources_session ON transcript_sources(scope_id, session_id)",
    """CREATE TABLE IF NOT EXISTS source_chunks (
        id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, source_id TEXT NOT NULL, seq INTEGER NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'error')),
        text TEXT NOT NULL, occurred_at TEXT NOT NULL,
        UNIQUE (scope_id, source_id, seq),
        FOREIGN KEY (scope_id, source_id) REFERENCES transcript_sources(scope_id, source_id) ON DELETE CASCADE
    )""",
    # An author's agreement to show their sessions to a shared audience, from `agreed_at` on.
    """CREATE TABLE IF NOT EXISTS transcript_consents (
        scope_id TEXT NOT NULL, author_id TEXT NOT NULL REFERENCES users(id), agreed_at TEXT NOT NULL,
        PRIMARY KEY (scope_id, author_id)
    )""",
    "CREATE INDEX IF NOT EXISTS facts_records ON facts(scope_id, kind) WHERE kind IN ('problem', 'fix')",
    """CREATE TABLE IF NOT EXISTS fact_links (
        scope_id TEXT NOT NULL, from_id TEXT NOT NULL, to_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('fixes', 'similar')), created_at TEXT NOT NULL,
        PRIMARY KEY (scope_id, from_id, to_id, kind),
        FOREIGN KEY (from_id, scope_id) REFERENCES facts(id, scope_id) ON DELETE CASCADE,
        FOREIGN KEY (to_id, scope_id) REFERENCES facts(id, scope_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS fact_links_to ON fact_links(scope_id, to_id)",
    """CREATE TABLE IF NOT EXISTS problem_events (
        id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, problem_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
        fix_id TEXT REFERENCES facts(id) ON DELETE SET NULL, author_id TEXT NOT NULL, client_id TEXT, at TEXT NOT NULL,
        FOREIGN KEY (problem_id, scope_id) REFERENCES facts(id, scope_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS problem_events_problem ON problem_events(scope_id, problem_id)",
)


def migrate(database):
    for statement in STATEMENTS:
        database.execute(statement)
    # What the owner has approved for one agent token, as a JSON list of names from `memory.PERMISSIONS`.
    if "permissions" not in [row[1] for row in database.execute("PRAGMA table_info(clients)")]:
        database.execute("ALTER TABLE clients ADD COLUMN permissions TEXT NOT NULL DEFAULT '[]'")
