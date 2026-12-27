import sqlite3
import subprocess
import sys
from pathlib import Path

from archivum_v2.memory import Memory

REPO = Path(__file__).parents[1]


def create_old_sources_database(path):
    with sqlite3.connect(path) as database:
        database.execute("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            )
        """)


def source_rows(path):
    with sqlite3.connect(path) as database:
        return database.execute(
            "SELECT agent, external_id, text, status, error, processed, attempts, retry_at "
            "FROM sources ORDER BY external_id"
        ).fetchall()


def test_copy_later_private_sources_back_copies_only_missing_private_rows(tmp_path):
    upgraded = tmp_path / "upgraded.sqlite"
    restored = tmp_path / "restored.sqlite"
    create_old_sources_database(restored)
    upgraded_memory = Memory(upgraded)
    old_private = upgraded_memory.capture("claude", "already-present", "old private text")
    upgraded_memory.capture("claude", "later-private", "later private text")
    upgraded_memory.capture("claude", "later-company", "later company text", scope_id="company")
    with sqlite3.connect(restored) as database, sqlite3.connect(upgraded) as source:
        row = source.execute(
            "SELECT id, agent, external_id, text, digest, recorded_at FROM sources WHERE id = ?",
            (old_private,),
        ).fetchone()
        database.execute(
            "INSERT INTO sources(id, agent, external_id, text, digest, recorded_at, status, processed) "
            "VALUES (?, ?, ?, ?, ?, ?, 'done', 1)",
            row,
        )

    result = subprocess.run(
        [sys.executable, "scripts/copy_private_sources_back.py", str(upgraded), str(restored)],
        capture_output=True,
        text=True,
        cwd=REPO,
    )

    assert result.returncode == 0, result.stderr
    assert "Copied 1 private source" in result.stdout
    assert source_rows(restored) == [
        ("claude", "already-present", "old private text", "done", None, 1, 0, None),
        ("claude", "later-private", "later private text", "pending", None, 0, 0, None),
    ]

    second = subprocess.run(
        [sys.executable, "scripts/copy_private_sources_back.py", str(upgraded), str(restored)],
        capture_output=True,
        text=True,
        cwd=REPO,
    )

    assert second.returncode == 0, second.stderr
    assert "Copied 0 private sources" in second.stdout
    assert source_rows(restored) == [
        ("claude", "already-present", "old private text", "done", None, 1, 0, None),
        ("claude", "later-private", "later private text", "pending", None, 0, 0, None),
    ]
