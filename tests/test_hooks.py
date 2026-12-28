import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from archivum_v2.hooks import Spool, capture_all, extract_line


@pytest.mark.parametrize("record,expected", [
    ({"type": "user", "message": {"role": "user", "content": "I moved to Seattle"}}, "user: I moved to Seattle"),
    ({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "Noted"}]}}, "assistant: Noted"),
    ({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "I like coffee"}]}}, "user: I like coffee"),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "secret"}}, ""),
])
def test_agent_transcript_records(record, expected):
    assert extract_line(json.dumps(record)) == expected


def test_spool_tracks_appends_and_retry(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "First fact"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    first = spool.pending()[0]
    spool.capture("claude", "session", transcript)
    assert len(spool.pending()) == 1
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Second fact"}}) + "\n")
    spool.capture("claude", "session", transcript)
    assert len(spool.pending()) == 2
    assert "First fact" in first["text"]
    assert "Second fact" in spool.pending()[1]["text"]
    spool.ack(first["external_id"])
    assert len(Spool(tmp_path / "spool.sqlite").pending()) == 1


def test_malformed_transcript_is_not_acknowledged(tmp_path):
    """Nothing in it can be read yet, so nothing is passed."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type": invalid}\n')
    spool = Spool(tmp_path / "spool.sqlite")
    with pytest.raises(ValueError):
        spool.capture("codex", "session", transcript)
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "recovered"}}) + "\n")
    spool.capture("codex", "session", transcript)
    assert "recovered" in spool.pending()[0]["text"]


def test_incomplete_line_waits_for_completion(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type": "user"')
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    assert spool.pending() == []
    with transcript.open("a") as stream:
        stream.write(', "message": {"role":"user","content":"finished"}}\n')
    spool.capture("claude", "session", transcript)
    assert "finished" in spool.pending()[0]["text"]


def test_unrecognized_transcript_is_reported(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "unsupported", "content": "important"}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    with pytest.raises(ValueError, match="no supported conversation"):
        spool.capture("codex", "session", transcript)
    assert spool.pending() == []


def test_known_secret_shapes_are_redacted_before_spooling(tmp_path):
    transcript = tmp_path / "session.jsonl"
    secret = "sk-" + "a" * 30
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": f"My key is {secret}"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    assert secret not in spool.pending()[0]["text"]
    assert "REDACTED" in spool.pending()[0]["text"]


def test_large_transcript_can_be_drained_without_losing_tail(tmp_path):
    transcript = tmp_path / "session.jsonl"
    first = {"type": "user", "message": {"role": "user", "content": "a" * 210000}}
    last = {"type": "user", "message": {"role": "user", "content": "tail fact"}}
    transcript.write_text(json.dumps(first) + "\n" + json.dumps(last) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    capture_all(spool, "claude", "session", transcript)
    assert len(spool.pending()) == 2
    assert "tail fact" in spool.pending()[-1]["text"]


def test_queued_chunks_only_go_to_their_destination(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("".join(json.dumps({"type": "user", "message": {"role": "user", "content": f"Fact {i}"}}) + "\n" for i in range(1)))
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript, "https://test.example")
    assert spool.pending("https://main.example") == []
    assert len(spool.pending("https://test.example")) == 1
    item = spool.pending("https://test.example")[0]
    assert {"external_id", "agent", "text"} <= set(item)
    spool.ack(item["external_id"])
    assert spool.pending("https://test.example") == []


def test_upgraded_spool_continues_old_private_cursor(tmp_path):
    transcript = tmp_path / "session.jsonl"
    first = json.dumps({"type": "user", "message": {"role": "user", "content": "old private"}}) + "\n"
    transcript.write_text(first)
    stat = transcript.stat()
    key = hashlib.sha256(f"claude:session:{transcript.resolve()}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()
    spool_path = tmp_path / "spool.sqlite"
    with sqlite3.connect(spool_path) as database:
        database.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE cursors (key TEXT PRIMARY KEY, offset INTEGER NOT NULL, private_key_open INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE queue_destinations (external_id TEXT PRIMARY KEY, destination TEXT NOT NULL);
        """)
        database.execute("INSERT INTO settings VALUES ('machine', 'machine')")
        database.execute("INSERT INTO cursors VALUES (?, ?, 0)", (key, len(first.encode())))

    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "new private"}}) + "\n")
    spool = Spool(spool_path)
    spool.capture("claude", "session", transcript)

    assert "new private" in spool.pending()[0]["text"]


def test_upgraded_spool_accepts_old_hook_queue_insert(tmp_path):
    spool_path = tmp_path / "spool.sqlite"
    Spool(spool_path)

    with sqlite3.connect(spool_path) as database:
        database.execute("INSERT INTO queue VALUES ('legacy', 'claude', 'old hook text')")

    assert Spool(spool_path).pending()[0]["text"] == "old hook text"


def test_the_private_spool_takes_no_company_text(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Synthetic company text"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    for refused in (lambda: spool.capture("codex", "session", transcript, "https://test.example", scope_id="company"),
                    lambda: spool.pending("https://test.example", scope_id="company")):
        with pytest.raises(ValueError, match="scope_id must be private"):
            refused()
    with sqlite3.connect(spool.path) as database:
        assert [database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("queue", "company_queue", "cursors")] == [0, 0, 0]


def test_existing_company_queue_rows_migrate_out_of_legacy_queue(tmp_path):
    spool_path = tmp_path / "spool.sqlite"
    with sqlite3.connect(spool_path) as database:
        database.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE cursors (
                key TEXT PRIMARY KEY, offset INTEGER NOT NULL,
                scope_id TEXT NOT NULL DEFAULT 'private:owner',
                destination TEXT, session_id TEXT,
                private_key_open INTEGER NOT NULL DEFAULT 0,
                private_paused_open INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE queue_metadata (
                external_id TEXT PRIMARY KEY,
                scope_id TEXT NOT NULL DEFAULT 'private:owner',
                project_id TEXT, repo_id TEXT, client_id TEXT, session_id TEXT,
                branch TEXT, kind TEXT NOT NULL DEFAULT 'session'
            );
            CREATE TABLE queue_destinations (external_id TEXT PRIMARY KEY, destination TEXT NOT NULL);
        """)
        database.execute("INSERT INTO queue VALUES ('company-row', 'claude', 'old company queued text')")
        database.execute(
            "INSERT INTO queue_metadata VALUES ('company-row', 'company', 'project-a', 'github.com/hexera/project-a', 'company-client', 'session', NULL, 'session')"
        )
        database.execute("INSERT INTO queue_destinations VALUES ('company-row', 'https://test.example')")

    spool = Spool(spool_path)

    with sqlite3.connect(spool_path) as database:
        private = database.execute("SELECT text FROM queue").fetchall()
        company = database.execute("SELECT text FROM company_queue").fetchall()
    assert private == [] and company == [("old company queued text",)]
    assert spool.pending("https://test.example") == []


def test_a_session_an_earlier_version_shared_is_not_captured_privately(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Earlier company text"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("codex", "session", transcript, "https://test.example", enabled=False)
    with sqlite3.connect(spool.path) as database:
        database.execute("UPDATE cursors SET scope_id = 'company'")
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Later text"}}) + "\n")
    with pytest.raises(ValueError, match="scope changed"):
        spool.mark_session("codex", "session", transcript, "https://test.example")
    with pytest.raises(ValueError, match="scope changed"):
        spool.capture("codex", "session", transcript, "https://test.example")
    assert spool.pending("https://test.example") == []


def test_text_from_a_paused_stop_is_not_queued(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Said while paused"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("codex", "paused-session", transcript, "https://test.example", enabled=False)
    assert spool.pending("https://test.example") == []


def test_pending_limit_is_applied_in_query(tmp_path):
    transcript = tmp_path / "session.jsonl"
    spool = Spool(tmp_path / "spool.sqlite")
    for index in range(7):
        with transcript.open("a") as stream:
            stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": f"Fact {index}"}}) + "\n")
        spool.capture("claude", "session", transcript)
    assert len(spool.pending()) == 7
    assert [item["text"] for item in spool.pending(limit=5)] == [item["text"] for item in spool.pending()[:5]]


def test_repo_name_prefers_origin_then_toplevel_then_none(tmp_path):
    import subprocess
    from archivum_v2.hooks import repo_name

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    repo = tmp_path / "checkout"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "git@github.com:perceo-ai/Archivum.git")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    assert repo_name(str(repo)) == "archivum"
    worktree = tmp_path / "postmarketos"
    git(repo, "worktree", "add", "-q", str(worktree))
    assert repo_name(str(worktree / ".")) == "archivum"
    git(repo, "remote", "set-url", "origin", "https://github.com/x/Y.git")
    assert repo_name(str(repo)) == "y"
    plain = tmp_path / "garden"
    plain.mkdir()
    git(plain, "init", "-q")
    assert repo_name(str(plain)) == "garden"
    assert repo_name(str(tmp_path / "missing")) is None
    loose = tmp_path / "loose"
    loose.mkdir()
    assert repo_name(str(loose)) is None


def test_repo_name_reads_git_config_without_running_git(tmp_path, monkeypatch):
    import subprocess
    from archivum_v2 import hooks

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    repo = tmp_path / "checkout"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "git@github.com:perceo-ai/Archivum.git")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    worktree = tmp_path / "postmarketos"
    git(repo, "worktree", "add", "-q", str(worktree))
    plain = tmp_path / "garden"
    plain.mkdir()
    git(plain, "init", "-q")

    def slow(*args, **kwargs):  # a loaded machine: git never answers in time
        raise subprocess.TimeoutExpired(args[0], 0.5)

    monkeypatch.setattr(hooks.subprocess, "run", slow)
    assert hooks.repo_name(str(repo / "src")) == "archivum"
    assert hooks.repo_name(str(worktree)) == "archivum"
    assert hooks.repo_name(str(plain)) == "garden"
