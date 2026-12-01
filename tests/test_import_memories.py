import importlib.util
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory

spec = importlib.util.spec_from_file_location("import_memories", Path(__file__).parent.parent / "scripts/import_memories.py")
import_memories = importlib.util.module_from_spec(spec)
spec.loader.exec_module(import_memories)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fake_home(tmp_path):
    home = tmp_path / "home"
    write(home / ".claude/projects/-repo/memory/MEMORY.md", "- [Prefers tea](tea.md)")
    write(home / ".claude/projects/-repo/memory/tea.md", "The owner prefers tea.")
    write(home / ".claude/projects/-repo/memory/creds.md", "Admin panel password: Hunter2024x")
    write(home / ".claude/projects/-repo/memory/empty.md", "  ")
    write(home / ".claude/projects/-repo/transcript.jsonl", '{"role": "user"}')
    write(home / ".claude/CLAUDE.md", "Always answer in plain prose.")
    write(home / ".codex/AGENTS.md", "Use uv for Python.")
    write(home / ".codex/memories/notes/editor.md", "The owner edits with Zed.")
    write(home / ".codex/sessions/rollout.jsonl", '{"role": "user"}')
    database = sqlite3.connect(home / ".codex/memories_1.sqlite")
    database.execute("CREATE TABLE stage1_outputs (thread_id TEXT, raw_memory TEXT)")
    database.execute("INSERT INTO stage1_outputs VALUES ('t1', 'The owner lives in Seattle.')")
    database.commit()
    database.close()
    return home


def test_collect_finds_memories_skips_indexes_transcripts_and_credentials(tmp_path):
    items = {item["name"]: item for item in import_memories.collect(fake_home(tmp_path))}
    assert set(items) == {
        "~/.claude/projects/-repo/memory/tea.md",
        "~/.claude/projects/-repo/memory/creds.md",
        "~/.claude/projects/-repo/memory/empty.md",
        "~/.claude/CLAUDE.md",
        "~/.codex/memories/notes/editor.md",
        "~/.codex/memories_1.sqlite#t1",
        "~/.codex/AGENTS.md",
    }
    assert items["~/.claude/projects/-repo/memory/creds.md"]["skip"] == "looks like credentials"
    assert items["~/.claude/projects/-repo/memory/empty.md"]["skip"] == "empty"
    assert items["~/.claude/projects/-repo/memory/tea.md"]["agent"] == "import:claude-memory"
    assert items["~/.codex/memories_1.sqlite#t1"]["agent"] == "import:codex-memory"
    assert "The owner prefers tea." in items["~/.claude/projects/-repo/memory/tea.md"]["text"]


def test_credential_check_ignores_mentions_of_the_word():
    assert not import_memories.looks_like_credentials("The token lives in the macOS keyring; set GH_TOKEN in CI.")
    assert import_memories.looks_like_credentials("api_key = abcd1234efgh")
    assert import_memories.looks_like_credentials("use ghp_" + "a" * 30)


def test_import_is_idempotent_through_the_capture_api(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    token = memory.issue_client("importer", "agent")["token"]
    client = TestClient(create_app(memory, lambda text, candidates: [], worker=False), headers={"Authorization": f"Bearer {token}"})
    items = import_memories.collect(fake_home(tmp_path))
    first = import_memories.submit(items, client)
    second = import_memories.submit(items, client)
    assert [row["result"] for row in first].count("submitted") == 5
    assert [row["id"] for row in first if "id" in row] == [row["id"] for row in second if "id" in row]
    assert len(memory.sources()) == 5
    existing = [source["external_id"] for source in memory.sources()]
    third = import_memories.submit(items, client, existing)
    assert {row["result"] for row in third} == {"already imported", "skipped"}


def test_unreadable_codex_database_is_reported_not_silently_empty(tmp_path):
    home = tmp_path / "home"
    write(home / ".codex/memories_1.sqlite", "not a database")
    items = import_memories.collect(home)
    assert len(items) == 1 and items[0]["skip"].startswith("unreadable")
