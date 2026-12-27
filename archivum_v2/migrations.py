# Version 4 belongs to company capture and 6 to the vault; 5 is session search.
CURRENT_SCHEMA_VERSION = 5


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
