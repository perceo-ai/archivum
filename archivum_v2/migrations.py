CURRENT_SCHEMA_VERSION = 6  # 4 belongs to company capture, 5 to session search

# Version 6: vault pages. Keyword indexes are created per scope by vault.register_namespace.
VAULT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS vault_namespaces (
        namespace TEXT PRIMARY KEY, scope_id TEXT NOT NULL, revision TEXT, synced_at TEXT,
        UNIQUE(scope_id, namespace)
    )""",
    """CREATE TABLE IF NOT EXISTS vault_clients (
        client_id TEXT PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
        namespace TEXT NOT NULL REFERENCES vault_namespaces(namespace)
    )""",
    # A deleted page keeps its row as a tombstone: the path and revision, but no source and no text.
    """CREATE TABLE IF NOT EXISTS pages (
        id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, namespace TEXT NOT NULL, path TEXT NOT NULL,
        source_id TEXT REFERENCES sources(id) ON DELETE CASCADE,
        title TEXT NOT NULL, kind TEXT NOT NULL, project TEXT, digest TEXT, revision TEXT NOT NULL,
        attribution TEXT, committed_at TEXT, synced_at TEXT NOT NULL, deleted_at TEXT,
        UNIQUE(namespace, path), UNIQUE(scope_id, id),
        CHECK ((source_id IS NULL) = (deleted_at IS NOT NULL)),
        FOREIGN KEY (scope_id, namespace) REFERENCES vault_namespaces(scope_id, namespace)
    )""",
    "CREATE INDEX IF NOT EXISTS pages_source ON pages(source_id)",
    """CREATE TABLE IF NOT EXISTS page_sections (
        id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, page_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        heading TEXT NOT NULL, text TEXT NOT NULL, UNIQUE(page_id, seq),
        FOREIGN KEY (scope_id, page_id) REFERENCES pages(scope_id, id) ON DELETE CASCADE
    )""",
)


class UnsupportedSchemaVersion(RuntimeError):
    pass


class SkippedMigration(RuntimeError):
    pass


def user_version(database):
    return database.execute("PRAGMA user_version").fetchone()[0]


def set_user_version(database, version):
    database.execute(f"PRAGMA user_version = {int(version)}")


def applied_steps(database, version):
    """Versions this database has run, recorded from version 5 on. Before that, versions shipped in order."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_steps'").fetchone():
        database.execute("CREATE TABLE schema_steps (version INTEGER PRIMARY KEY)")
        database.executemany("INSERT INTO schema_steps VALUES (?)", [(step,) for step in range(1, min(version, 4) + 1)])
    return {row[0] for row in database.execute("SELECT version FROM schema_steps")}


def run(database, migrations, current=CURRENT_SCHEMA_VERSION):
    version = user_version(database)
    if version > current:
        raise UnsupportedSchemaVersion(f"database schema version {version} is newer than supported version {current}")
    # user_version is only the highest step, so a lower one that was deployed later would be missed silently.
    applied = applied_steps(database, version)
    skipped = [target for target, _ in migrations if target <= version and target not in applied]
    if skipped:
        raise SkippedMigration(f"database is at schema version {version} but never ran version {', '.join(map(str, skipped))}. "
                               "Restore the backup from before that upgrade, then deploy the versions in order")
    for target, migrate in migrations:
        if version < target:
            migrate(database)
            database.execute("INSERT OR IGNORE INTO schema_steps VALUES (?)", (target,))
            set_user_version(database, target)
            version = target


def add_vault(database):
    for statement in VAULT_SCHEMA:
        database.execute(statement)
