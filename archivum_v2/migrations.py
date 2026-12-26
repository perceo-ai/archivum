CURRENT_SCHEMA_VERSION = 2


class UnsupportedSchemaVersion(RuntimeError):
    pass


def user_version(database):
    return database.execute("PRAGMA user_version").fetchone()[0]


def set_user_version(database, version):
    database.execute(f"PRAGMA user_version = {int(version)}")


def run(database, migrations, current=CURRENT_SCHEMA_VERSION):
    version = user_version(database)
    if version > current:
        raise UnsupportedSchemaVersion(f"database schema version {version} is newer than supported version {current}")
    for target, migrate in migrations:
        if version < target:
            migrate(database)
            set_user_version(database, target)
            version = target
