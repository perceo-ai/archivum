"""Copy later private raw sources from an upgraded rollback database.

Usage:
    python scripts/copy_private_sources_back.py /path/to/upgraded.sqlite /path/to/restored-old.sqlite

The restored database is the old-code database put back during rollback. The
upgraded database is the set-aside file printed by restore_backup. Only missing
private source rows are copied, and they are reset to pending so the old server
can extract facts with its own code path.
"""

import argparse
import sqlite3
from pathlib import Path


SOURCE_COLUMNS = ("id", "agent", "external_id", "text", "digest", "recorded_at")
RESET_VALUES = {
    "status": "pending",
    "error": None,
    "processed": 0,
    "attempts": 0,
    "retry_at": None,
}


def columns(database, table):
    return {row[1] for row in database.execute(f"PRAGMA table_info({table})")}


def validate(upgraded, restored):
    if not upgraded.is_file():
        raise ValueError("upgraded database does not exist")
    if not restored.is_file():
        raise ValueError("restored database does not exist")
    if upgraded.resolve(strict=False) == restored.resolve(strict=False):
        raise ValueError("upgraded and restored databases must be different files")


def copy_private_sources(upgraded, restored):
    upgraded, restored = Path(upgraded), Path(restored)
    validate(upgraded, restored)
    with sqlite3.connect(upgraded) as source, sqlite3.connect(restored) as target:
        source_columns = columns(source, "sources")
        target_columns = columns(target, "sources")
        missing_source = set(SOURCE_COLUMNS) - source_columns
        missing_target = set(SOURCE_COLUMNS) - target_columns
        if missing_source:
            raise ValueError(f"upgraded sources table is missing: {', '.join(sorted(missing_source))}")
        if missing_target:
            raise ValueError(f"restored sources table is missing: {', '.join(sorted(missing_target))}")
        if "scope_id" not in source_columns:
            raise ValueError("upgraded sources table has no scope_id column")

        existing = {
            (row[0], row[1])
            for row in target.execute("SELECT agent, external_id FROM sources")
        }
        existing_ids = {row[0] for row in target.execute("SELECT id FROM sources")}
        insert_columns = [column for column in SOURCE_COLUMNS if column in target_columns]
        for column in RESET_VALUES:
            if column in target_columns:
                insert_columns.append(column)

        copied = 0
        # Vault pages are left out: Git still holds them, and the old server would extract facts from them.
        not_pages = "AND id NOT IN (SELECT source_id FROM pages WHERE source_id IS NOT NULL)" if columns(source, "pages") else ""
        rows = source.execute(
            "SELECT id, agent, external_id, text, digest, recorded_at "
            f"FROM sources WHERE scope_id = 'private:owner' {not_pages} ORDER BY recorded_at, id"
        )
        for row in rows:
            values = dict(zip(SOURCE_COLUMNS, row))
            if (values["agent"], values["external_id"]) in existing or values["id"] in existing_ids:
                continue
            values.update(RESET_VALUES)
            placeholders = ", ".join("?" for _ in insert_columns)
            quoted = ", ".join(insert_columns)
            target.execute(
                f"INSERT INTO sources({quoted}) VALUES ({placeholders})",
                [values[column] for column in insert_columns],
            )
            existing.add((values["agent"], values["external_id"]))
            existing_ids.add(values["id"])
            copied += 1
        return copied


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("upgraded")
    parser.add_argument("restored")
    args = parser.parse_args(argv)
    copied = copy_private_sources(args.upgraded, args.restored)
    suffix = "" if copied == 1 else "s"
    print(f"Copied {copied} private source{suffix}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
