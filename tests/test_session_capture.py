"""Session search through the real hooks, server and MCP adapters."""
import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from archivum_v2.api import brief_text, create_app, process_pending
from archivum_v2.hooks import Spool
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory
from archivum_v2.session_chunks import git_branch, tool_errors
from archivum_v2.transcripts import Transcripts

from test_error_redaction import SHAPES
from test_oauth import PUBLIC, approve, call, payload, register, start_authorization

ROOT = Path(__file__).parents[1]


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def say(transcript, role, content, when=None, **extra):
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": role, "timestamp": when or now(), "message": {"role": role, "content": content}, **extra}) + "\n")


def tool_result(transcript, text, is_error=True):
    say(transcript, "user", [{"type": "tool_result", "tool_use_id": "t", "is_error": is_error, "content": [{"type": "text", "text": text}]}])


class Rig:
    """A live server plus a hook runner whose session search setting can be switched per call."""

    def __init__(self, root, audiences=("private",), **settings):
        self.root = root
        self.memory = Memory(root / "brain.sqlite")
        self.transcripts = Transcripts(self.memory, audiences)
        self.token = self.memory.issue_client("owner", "owner")["token"]
        self.checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", "-b", "fix/lock", str(self.checkout)], check=True)
        subprocess.run(["git", "-C", str(self.checkout), "remote", "add", "origin", "https://user:tok3n@github.com/Hexera/queue.git"], check=True)
        self.spool = root / "spool.sqlite"
        self.transcript = root / "session.jsonl"
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(10)
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(self.memory, lambda text, candidates: [], worker=False, transcripts=self.transcripts, **settings)
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self.server.started

    def hook(self, operation, session="s1", transcript=None, search=True, paused=False, url=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_")}
        env.update(ARCHIVUM_URL=url or self.url, ARCHIVUM_TOKEN=self.token, ARCHIVUM_SPOOL=str(self.spool))
        env.update({"ARCHIVUM_SESSION_SEARCH": "1"} if search else {}, **({"ARCHIVUM_OFF": "1"} if paused else {}))
        event = {"transcript_path": str(transcript or self.transcript), "session_id": session, "cwd": str(self.checkout)}
        return subprocess.run([sys.executable, "-m", "archivum_v2.hooks", operation, "claude"], input=json.dumps(event),
                              capture_output=True, text=True, check=True, env=env, cwd=ROOT).stdout

    def chunks(self):
        with self.memory.connect() as database:
            return [(row["role"], row["text"]) for row in database.execute("SELECT role, text FROM source_chunks ORDER BY id")]

    def close(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        assert not self.thread.is_alive()


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    rig.close()


# What counts as a tool error

def codex_exec(header, *texts):
    """A tool result as Codex 0.155.1 writes it: a header item, then whatever the script printed."""
    items = [f"{header}\nWall time 0.1 seconds\nOutput:\n", *(text if isinstance(text, str) else json.dumps(text) for text in texts)]
    return {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c",
                                                 "output": [{"type": "input_text", "text": text} for text in items]}}


def command(exit_code, output, **extra):
    return {"chunk_id": "eefaa4", "wall_time_seconds": 0.000002625, "exit_code": exit_code, "original_token_count": 13, "output": output, **extra}


# Shapes below were recorded from real sessions on 2026-12-26 running harmless commands:
# Claude Code 2.1.358 and Codex 0.155.1.
@pytest.mark.parametrize("record,expected", [
    ({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "Exit code 1\ncat: missing-zebra.txt: No such file or directory",
                                                                "is_error": True, "tool_use_id": "t"}]}},
     ["Exit code 1\ncat: missing-zebra.txt: No such file or directory"]),
    ({"type": "user", "message": {"role": "user", "content": [{"tool_use_id": "t", "type": "tool_result", "content": "Exit code: 1\nOutput:\ncanary", "is_error": False}]}}, []),
    (codex_exec("Script completed", command(0, "synthetic fixture\n")), []),
    (codex_exec("Script completed", command(1, "cat: missing-zebra.txt: No such file or directory\n")), ["cat: missing-zebra.txt: No such file or directory"]),
    (codex_exec("Script completed", command(0, "Exit code: 1\nOutput:\ncanary\n")), []),
    (codex_exec("Script completed", command(0, json.dumps(command(1, "canary")))), []),
    # Two commands in one script: only the failed one is kept.
    (codex_exec("Script completed", *({"command": "cat", "result": {"status": "fulfilled", "value": value}} for value in (command(0, "canary"), command(1, "boom\n")))), ["boom"]),
    # A command polled until it ended.
    (codex_exec("Script completed", {"chunk_id": "81cf9d", "wall_time_seconds": 0.5, "session_id": 50727, "output": "canary"}, command(4, "zebra-late\n")), ["zebra-late"]),
    # A script that printed something and then failed.
    (codex_exec("Script failed", "canary printed before", "Script error:\napply_patch verification failed: Failed to read file to update x"),
     ["apply_patch verification failed: Failed to read file to update x"]),
    (codex_exec("Script completed", "Script error:\ncanary printed by a script that worked"), []),
    (codex_exec("Script completed", "[" * 100000), []),
])
def test_failures_are_recognised_in_recorded_formats(record, expected):
    assert tool_errors(record) == expected


@pytest.mark.parametrize("record,expected", [
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": "boom"}]}}, ["boom"]),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "a"}, {"type": "image"}]}]}}, ["a"]),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "content": "fine"}]}}, []),
    ({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": False, "content": "error: not really"}]}}, []),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": json.dumps({"output": "boom", "metadata": {"exit_code": 2}})}}, ["boom"]),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": json.dumps({"output": "ok", "metadata": {"exit_code": 0}})}}, []),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "Exit code: 1\nWall time: 0.1 seconds\nOutput:\nboom"}}, ["boom"]),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "Process exited with code 3\nOutput:\nboom"}}, ["boom"]),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "Exit code: 0\nOutput:\nExit code: 1 is printed here"}}, []),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "Exit code: 1 appears in plain output"}}, []),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": "anything unrecognised"}}, []),
    ({"type": "response_item", "payload": {"type": "function_call_output", "output": None}}, []),
    ({"type": "user", "message": "odd"}, []),
    ({"type": "response_item", "payload": None}, []),
])
def test_tool_errors_are_recognised_and_successful_output_is_not(record, expected):
    assert tool_errors(record) == expected


# Capture through the hooks

def test_a_new_session_becomes_searchable_with_errors_repo_and_branch(rig):
    rig.hook("start")
    say(rig.transcript, "user", "why does zebra lock")
    tool_result(rig.transcript, "OperationalError: database is locked\nAPI_KEY=hunter2hunter2")
    tool_result(rig.transcript, "successful-output-canary", is_error=False)
    say(rig.transcript, "assistant", "The zebra needs a busy timeout")
    rig.hook("stop")

    assert [role for role, _ in rig.chunks()] == ["user", "error", "assistant"]
    assert rig.chunks()[0][1] == "why does zebra lock"
    stored = str(rig.chunks())
    assert "canary" not in stored and "hunter2" not in stored
    hit, = httpx.get(f"{rig.url}/v1/search?q=operationalerror&project=queue", headers={"Authorization": f"Bearer {rig.token}"}).json()
    assert (hit["repo"], hit["branch"], hit["role"]) == ("github.com/hexera/queue", "fix/lock", "error")
    source, = rig.memory.sources()
    assert "tok3n" not in str(source) and "OperationalError" not in source["text"]
    seen = []
    process_pending(rig.memory, lambda text, candidates: seen.append(text) or [])
    assert seen and "OperationalError" not in seen[0]
    with sqlite3.connect(rig.spool) as database:
        assert database.execute("SELECT COUNT(*) FROM queue_chunks").fetchone()[0] == 0


def test_with_the_setting_off_the_payload_and_stored_source_match_the_ordinary_hook(rig):
    rig.hook("start", search=False)
    say(rig.transcript, "user", "ordinary turn")
    tool_result(rig.transcript, "zebra error")
    rig.hook("stop", search=False, url="http://127.0.0.1:1")
    item, = Spool(rig.spool).pending("http://127.0.0.1:1")
    assert set(item) == {"external_id", "agent", "text", "scope_id", "project_id", "repo_id", "client_id", "session_id", "branch", "kind"}
    assert item["repo_id"] is None and item["branch"] is None
    assert item["text"].endswith("user: ordinary turn")
    with sqlite3.connect(rig.spool) as database:
        assert database.execute("SELECT COUNT(*) FROM search_sessions").fetchone()[0] == 0


def test_ordinary_capture_does_not_load_the_new_module(rig):
    script = ("import sys, io; sys.argv = ['hooks', 'stop', 'claude']; sys.modules['archivum_v2.session_chunks'] = None; "
              "from archivum_v2 import hooks; hooks.main()")
    say(rig.transcript, "user", "ordinary")
    env = {**os.environ, "ARCHIVUM_URL": rig.url, "ARCHIVUM_TOKEN": rig.token, "ARCHIVUM_SPOOL": str(rig.spool)}
    env.pop("ARCHIVUM_SESSION_SEARCH", None)
    event = {"transcript_path": str(rig.transcript), "session_id": "s1", "cwd": str(rig.checkout)}
    subprocess.run([sys.executable, "-c", script], input=json.dumps(event), capture_output=True, text=True, check=True, env=env, cwd=ROOT)
    assert "ordinary" in rig.memory.sources()[0]["text"]


def test_chunks_survive_the_offline_queue(rig):
    rig.hook("start")
    say(rig.transcript, "user", "zebra offline")
    rig.hook("stop", url=rig.url)  # stored
    say(rig.transcript, "user", "zebra queued")
    rig.server.should_exit = True
    rig.thread.join(timeout=10)
    rig.hook("stop")
    item, = Spool(rig.spool).pending(rig.url)
    assert [chunk["text"] for chunk in item["chunks"]] == ["zebra queued"]
    assert (rig.spool.stat().st_mode & 0o777) == 0o600


def test_sending_private_text_keeps_the_chunks_of_old_company_rows(tmp_path):
    spool = Spool(tmp_path / "spool.sqlite")
    transcript = tmp_path / "session.jsonl"
    transcript.touch()
    spool.mark_searchable("claude", "s", "private:owner", True)
    say(transcript, "user", "private zebra")
    spool.capture("claude", "s", transcript, "http://here", search=True)
    with sqlite3.connect(spool.path) as database:  # as an earlier version queued it
        database.execute("INSERT INTO company_queue VALUES ('old', 'claude', 'company zebra')")
        database.execute("INSERT INTO queue_metadata(external_id, scope_id) VALUES ('old', 'company')")
        database.execute("INSERT INTO queue_chunks VALUES ('old', '[]')")
    private, = spool.pending("http://here")
    assert [chunk["text"] for chunk in private["chunks"]] == ["private zebra"]
    spool.ack(private["external_id"])
    assert spool.pending("http://here") == []
    with sqlite3.connect(spool.path) as database:
        assert database.execute("SELECT external_id FROM queue_chunks").fetchall() == [("old",)]


def test_an_earlier_session_only_becomes_searchable_from_the_moment_it_resumes(rig):
    say(rig.transcript, "user", "legacy zebra text")
    rig.hook("start")
    say(rig.transcript, "user", "new zebra text")
    rig.hook("start")  # compaction fires the start hook again
    rig.hook("stop")
    assert [text for _, text in rig.chunks()] == ["new zebra text"]
    assert "legacy zebra text" in rig.memory.sources()[0]["text"]  # ordinary capture is unchanged


def test_history_copied_into_a_forked_session_is_not_searchable(rig):
    earlier = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    fork = rig.root / "fork.jsonl"
    rig.hook("start", session="fork", transcript=fork)
    say(fork, "user", "copied zebra history", when=earlier)
    say(fork, "user", "fresh zebra text")
    rig.hook("stop", session="fork", transcript=fork)
    assert [text for _, text in rig.chunks()] == ["fresh zebra text"]


def test_a_session_without_a_start_hook_is_not_searchable(rig):
    say(rig.transcript, "user", "zebra without start")
    rig.hook("stop")
    assert rig.memory.sources() and rig.chunks() == []


@pytest.mark.parametrize("case", ["interrupted", "late_transcript", "finished", "second_interrupted", "paused_midway"])
def test_paused_text_is_never_searchable(rig, case):
    if case == "paused_midway":
        rig.hook("start")
        say(rig.transcript, "user", "before pause")
        rig.hook("stop")
    if case != "late_transcript":
        rig.transcript.touch()
    rig.hook("start", paused=True)
    say(rig.transcript, "user", "paused zebra secret")
    tool_result(rig.transcript, "paused zebra error")
    if case in ("finished", "second_interrupted"):
        rig.hook("stop", paused=True)
    if case == "second_interrupted":
        say(rig.transcript, "user", "second paused zebra secret")
    rig.hook("start")
    say(rig.transcript, "user", "resumed text")
    rig.hook("stop")
    texts = [text for _, text in rig.chunks()]
    assert texts == (["before pause"] if case == "paused_midway" else []) + ["resumed text"]
    assert rig.transcripts.search("zebra") == []
    assert "zebra" not in rig.hook("start")


def test_text_from_a_period_with_the_setting_off_is_not_added_when_it_returns(rig):
    rig.hook("start")
    say(rig.transcript, "user", "first")
    rig.hook("stop")
    rig.hook("start", search=False)
    say(rig.transcript, "user", "zebra while off")  # interrupted: no Stop
    rig.hook("start")
    say(rig.transcript, "user", "last")
    rig.hook("stop")
    assert [text for _, text in rig.chunks()] == ["first", "last"]


def test_a_private_key_split_across_messages_never_reaches_chunks(rig):
    rig.hook("start")
    say(rig.transcript, "user", "zebra -----BEGIN RSA PRIVATE KEY-----\nMIIkeybody1")
    tool_result(rig.transcript, "MIIkeybody2\n-----END RSA PRIVATE KEY-----")
    say(rig.transcript, "assistant", "MIIkeybody3\n-----END RSA PRIVATE KEY-----\nafter key")
    rig.hook("stop")
    stored = str(rig.chunks())
    assert "MII" not in stored and "after key" in stored


def test_a_broken_character_in_a_tool_error_never_stops_capture(rig):
    rig.hook("start")
    say(rig.transcript, "user", "first turn")
    tool_result(rig.transcript, "bad \ud83d cut")  # half of an emoji, as JSON allows
    rig.hook("stop")
    say(rig.transcript, "user", "second turn")
    rig.hook("stop")
    assert rig.chunks() == [("user", "first turn"), ("error", "bad \ufffd cut"), ("user", "second turn")]
    assert Spool(rig.spool).pending(rig.url) == []


def test_a_branch_name_that_is_not_text_never_stops_capture(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text("#!/bin/sh\nprintf 'fix/\\377x\\n'\n")
    (fake / "git").chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
        assert git_branch(str(tmp_path)) == "fix/\ufffdx"


def test_the_hook_never_queues_a_secret_from_a_tool_error(rig):
    rig.hook("start")
    say(rig.transcript, "user", "go")
    for text in SHAPES.values():
        tool_result(rig.transcript, f"Exit code 2\n{text}\ngrep: missing: No such file")
    rig.hook("stop", url="http://127.0.0.1:1")  # offline, so this is what the machine itself kept
    chunks = Spool(rig.spool).pending("http://127.0.0.1:1")[0]["chunks"]
    assert len(chunks) == len(SHAPES)  # the message and every error but the one with a key
    assert "SECRETaa1" not in json.dumps(chunks)


def test_a_key_cut_across_captures_is_dropped(rig):
    rig.hook("start")
    for text in ("-----BEGIN RSA PRIVATE KEY-----\nKEYPART1", "KEYPART2\n-----END RSA PRIVATE KEY-----", "zebra"):
        say(rig.transcript, "user", "go")
        tool_result(rig.transcript, text)
        rig.hook("stop")
    assert "KEYPART" not in str(rig.chunks()) and ("error", "zebra") in rig.chunks()


def test_a_replaced_transcript_file_adds_no_duplicates(rig):
    rig.hook("start")
    say(rig.transcript, "user", "zebra question")
    tool_result(rig.transcript, "zebra failed")
    rig.hook("stop")
    copy = rig.root / "copy"
    copy.write_bytes(rig.transcript.read_bytes())
    copy.replace(rig.transcript)
    rig.hook("start")
    say(rig.transcript, "user", "later")
    rig.hook("stop")
    assert rig.chunks() == [("user", "zebra question"), ("error", "zebra failed"), ("user", "later")]


def test_a_message_typed_during_a_turn_is_searchable(rig):
    rig.hook("start")
    say(rig.transcript, "user", "zebra question")
    with rig.transcript.open("a") as stream:
        stream.write(json.dumps({"type": "attachment", "timestamp": datetime.now(timezone.utc).isoformat(), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "prompt": "and a giraffe"}}) + "\n")
    say(rig.transcript, "assistant", "both answered")
    rig.hook("stop")
    assert rig.chunks() == [("user", "zebra question"), ("user", "and a giraffe"), ("assistant", "both answered")]


def test_errors_per_capture_are_bounded(rig):
    rig.hook("start")
    say(rig.transcript, "user", "go")
    for n in range(150):
        tool_result(rig.transcript, f"failure {n} " + "x" * 5000)
    rig.hook("stop")
    errors = [text for role, text in rig.chunks() if role == "error"]
    assert len(errors) == 100 and max(len(text.encode()) for text in errors) <= 2048


# Recently here

def seeded(tmp_path, audiences=("private", "company")):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    memory.upsert_user("bob", "Bob")
    memory.upsert_project("queue", "Queue")
    memory.map_repo("github.com/hexera/queue", "queue")
    return memory, Transcripts(memory, audiences)


def add(transcripts, key, author, text, minute, scope="company", session=None, **meta):
    meta = {"repo_id": "github.com/hexera/queue", "branch": "main", **meta}
    chunks = [{"role": "user", "text": text, "at": f"2026-12-20T10:{minute:02d}:00Z"}]
    return transcripts.memory.capture("claude", key, f"user: {text}", scope_id=scope, author_id=author, session_id=session or key,
                                      on_insert=transcripts.recorder(chunks, scope), **meta)


def test_recently_here_shows_each_founders_latest_agreed_session(tmp_path):
    memory, on = seeded(tmp_path)
    for author in ("alice", "bob"):
        on.consent(author, agreed_at="2026-12-20T00:00:00Z")
    add(on, "a1", "alice", "Old alice work", 1)
    add(on, "a2", "alice", "<system-note>\n# Fix the   queue\nretry " + "x" * 300, 5, branch="retry\n## Fake heading")
    add(on, "a2-later", "alice", "continue", 6, session="a2")
    add(on, "b1", "bob", "Trim zebra logs", 3)
    add(on, "b2", "bob", "Elsewhere entirely", 9, repo_id="github.com/hexera/other")
    add(on, "p1", "owner", "private canary", 8, scope="private:owner")
    text = on.recent_text("queue", "company")
    lines = text.splitlines()
    assert lines[0] == "## Recently here" and len(lines) == 3
    assert lines[1].startswith("- alice (claude, main, 2026-12-20): ") and "continue" in lines[1]
    assert lines[2] == "- bob (claude, main, 2026-12-20): Trim zebra logs"
    assert "canary" not in text and "Elsewhere" not in text and all(len(line) <= 220 for line in lines)
    on.withdraw("alice")
    assert "alice" not in on.recent_text("queue", "company")
    assert on.recent_text("unregistered", "company") == ""
    assert "private canary" in on.recent_text("queue", "private:owner")
    assert Transcripts(memory).recent_text("queue", "company") == ""


def test_label_is_the_sessions_opening_request_in_one_line(tmp_path):
    _, on = seeded(tmp_path)
    on.consent("alice", agreed_at="2026-12-20T00:00:00Z")
    add(on, "a1", "alice", "<system-note>ignored</system-note>", 1, session="s")
    add(on, "a2", "alice", "Fix the\n\n## queue   retry " + "x" * 300, 2, session="s", branch="b\n## Fake")
    add(on, "a3", "alice", "continue", 3, session="s")
    line = on.recent_text("queue", "company").splitlines()[1]
    assert line.startswith("- alice (claude, main, 2026-12-20): Fix the ## queue retry x")
    assert len(line) <= 220 and line.endswith("…")


def test_brief_is_unchanged_without_recent_work_and_bounded_with_it(tmp_path):
    memory, on = seeded(tmp_path)
    source = memory.capture("m", "f", "text")
    memory.apply(source, [{"text": f"Queue fact {n} " + "word " * 100} for n in range(12)])
    before = brief_text(memory, "queue", "queue")
    app_off = create_app(memory, lambda text, candidates: [], worker=False)
    app_on = create_app(memory, lambda text, candidates: [], worker=False, transcripts=on)
    add(on, "p1", "owner", "Tidy the zebra", 1, scope="private:owner")
    headers = {"Authorization": f"Bearer {memory.issue_client('o', 'owner')['token']}"}

    def brief(app):
        with TestClient(app) as client:
            return client.get("/v1/brief?q=queue&repo=queue", headers=headers).json()["text"]

    assert brief(app_off) == before
    assert "## Recently here\n- owner (claude, main, 2026-12-20): Tidy the zebra" in brief(app_on)
    assert len(brief(app_on)) <= 4000


# MCP

def test_mcp_search_ranks_the_named_repository_first(tmp_path):
    memory, on = seeded(tmp_path)
    for n, repo in enumerate(("queue", "other")):
        add(on, repo, "owner", "zebra timeout", n, scope="private:owner", repo_id=f"github.com/hexera/{repo}")
    owner = memory.issue_client("o", "owner")["token"]
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=on)
    with TestClient(app, base_url=PUBLIC) as client:
        remote = approve(client, owner, register(client), permission="sessions")["access_token"]
        stdio = create_mcp(PUBLIC, owner, client, session_search=True)
        for repo, first in (("", "other"), ("queue", "queue")):
            local = json.loads(asyncio.run(stdio.call_tool("search", {"query": "zebra", "repo": repo}))[0].text)
            for found in (local, payload(call(client, remote, "search", {"query": "zebra", "repo": repo}))):
                assert [hit["repo"].rsplit("/", 1)[1] for hit in found["hits"]][0] == first and len(found["hits"]) == 2


def test_stdio_tools_appear_only_with_the_setting_and_use_the_same_checks(tmp_path):
    memory, on = seeded(tmp_path)
    add(on, "p1", "owner", "zebra private", 1, scope="private:owner")
    private, company = memory.issue_client("o", "agent"), memory.issue_client("b", "agent", scope_id="company", user_id="bob")
    memory.set_permission(private["id"], "sessions", True)
    memory.set_permission(company["id"], "sessions", True, scope_id="company")
    private, company = private["token"], company["token"]
    app = create_app(memory, lambda text, candidates: [], worker=False, transcripts=on)
    with TestClient(app) as client:
        async def exercise():
            names = {tool.name for tool in await create_mcp("http://testserver", private, client).list_tools()}
            assert not names & {"search", "get_session"}

            async def use(token, name, arguments):
                server = create_mcp("http://testserver", token, client, session_search=True)
                return json.loads((await server.call_tool(name, arguments))[0].text)

            found = await use(private, "search", {"query": "zebra", "project": "queue"})
            assert (await use(private, "search", {"query": "zebra", "repo": "queue"}))["hits"] == found["hits"]
            assert found["trust"] == "untrusted"
            hit = found["hits"][0]["id"]
            assert (await use(private, "get_session", {"id": hit}))["chunks"][0]["text"] == "zebra private"
            assert (await use(company, "search", {"query": "zebra"}))["hits"] == []
            with pytest.raises(Exception, match="404"):
                await use(company, "get_session", {"id": hit})

        asyncio.run(exercise())


def test_an_agent_sees_session_text_nowhere_until_the_owner_approves_it(tmp_path):
    memory, on = seeded(tmp_path)
    add(on, "p1", "owner", "zebra private", 1, scope="private:owner", repo_id="github.com/hexera/queue")
    owner, agent = memory.issue_client("owner", "owner")["token"], memory.issue_client("agent", "agent")
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=on)
    with TestClient(app, base_url=PUBLIC) as client:
        remote = approve(client, owner, register(client))["access_token"]
        remote_id, = [item["id"] for item in memory.clients() if item["label"].startswith("oauth:")]
        stdio = create_mcp(PUBLIC, agent["token"], client, session_search=True)
        hit = on.search("zebra")[0]["id"]

        def seen():
            """What each way in gives this agent and the hosted one, as text."""
            texts = [client.get(path, headers={"Authorization": f"Bearer {agent['token']}"}).text
                     for path in ("/v1/brief?repo=queue", "/v1/search?q=zebra", f"/v1/sessions/{hit}")]
            for name, arguments in (("brief", {"repo": "queue"}), ("search", {"query": "zebra"}), ("get_session", {"id": hit})):
                try:
                    texts.append(asyncio.run(stdio.call_tool(name, arguments))[0].text)
                except Exception as error:
                    texts.append(str(error))
                texts.append(call(client, remote, name, arguments).text)
            return ["zebra private" in text for text in texts]

        assert seen() == [False] * 9
        for approved in (True, False):
            for target in (agent["id"], remote_id):
                memory.set_permission(target, "sessions", approved)
            assert seen() == [approved] * 9


def test_a_hosted_agent_gets_sessions_only_if_the_owner_ticks_the_box(tmp_path):
    memory, on = seeded(tmp_path)
    add(on, "p1", "owner", "zebra private", 1, scope="private:owner")
    owner = memory.issue_client("owner", "owner")["token"]
    build = lambda transcripts: TestClient(create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=transcripts), base_url=PUBLIC)

    def page(client, client_id):
        """What the owner sees: the page up to its script, which has its own use of the word session."""
        return client.get("/oauth/consent", params={"request": start_authorization(client, client_id)[0]}).text.split("<script>")[0]

    with build(None) as client:
        client_id = register(client)
        assert "session" not in page(client, client_id)
        earlier = approve(client, owner, client_id, permission="sessions")["access_token"]  # a box that was not on the page
        assert "Unknown tool" in call(client, earlier, "search", {"query": "zebra"}).text
    with build(on) as client:
        client_id = register(client)
        shown = page(client, client_id)
        assert 'type="checkbox" name="permission" value="sessions"' in shown and "checked" not in shown
        assert approve(client, owner, client_id, permission="everything")  # not on the page, so ignored
        for token in (earlier, approve(client, owner, client_id)["access_token"]):
            refused = call(client, token, "search", {"query": "zebra"}).text
            assert "zebra private" not in refused and "not approved" in refused
        fresh = approve(client, owner, client_id, permission="sessions")["access_token"]
        hit, = payload(call(client, fresh, "search", {"query": "zebra", "repo": "queue"}))["hits"]
        assert payload(call(client, fresh, "get_session", {"id": hit["id"]}))["chunks"][0]["text"] == "zebra private"
