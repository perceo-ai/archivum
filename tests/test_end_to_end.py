import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import hashlib
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from archivum_v2.api import create_app, process_pending
from archivum_v2.hooks import Spool, capture_all, send_pending
from archivum_v2.memory import Memory


def append_transcript(transcript, role, content):
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": role, "message": {"role": role, "content": content}}) + "\n")


@pytest.fixture
def running_server(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    extractor = lambda text, candidates: [{"text": "The owner enjoys synthetic coffee"}]
    token = memory.issue_client("test owner", "owner")["token"]
    app = create_app(memory, extractor, worker=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(10)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    yield f"http://127.0.0.1:{port}", memory, extractor, token
    server.should_exit = True
    thread.join(timeout=10)
    listener.close()
    assert not thread.is_alive()


def test_transcript_to_http_memory_to_next_session(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "I enjoy synthetic coffee"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    capture_all(spool, "claude", "session", transcript)
    with pytest.raises(httpx.HTTPError):
        send_pending(spool, "http://127.0.0.1:1", token)
    assert len(spool.pending()) == 1
    send_pending(spool, url, token)
    assert spool.pending() == []
    process_pending(memory, extractor)
    capture_all(spool, "claude", "session", transcript)
    assert spool.pending() == []
    response = httpx.get(f"{url}/v1/brief", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    assert "synthetic coffee" in response.json()["text"]


def run_hook(operation, url, token, spool, transcript, session="session", extra_env=None):
    env = {
        **os.environ,
        "ARCHIVUM_URL": url,
        "ARCHIVUM_TOKEN": token,
        "ARCHIVUM_SPOOL": str(spool),
        **(extra_env or {}),
    }
    event = {"transcript_path": str(transcript), "session_id": session, "cwd": str(transcript.parent)}
    return subprocess.run(
        [sys.executable, "-m", "archivum_v2.hooks", operation, "claude"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=True,
        env=env,
        cwd=Path(__file__).parents[1],
    )


def test_company_hook_captures_transcript_created_after_start(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    project = memory.upsert_project("project-a", "Project A")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/hexera/project-a.git"], check=True, capture_output=True)
    memory.map_repo("github.com/hexera/project-a", project["id"])
    company = memory.issue_client("company", "agent", scope_id="company", user_id="alice")
    app = create_app(memory, lambda text, candidates: [], worker=False, company_capture_enabled=True)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(10)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        url = f"http://127.0.0.1:{port}"
        transcript = repo / "session.jsonl"
        spool = tmp_path / "spool.sqlite"
        env = {
            "ARCHIVUM_SCOPE": "company",
            "ARCHIVUM_COMPANY_CAPTURE": "1",
            "ARCHIVUM_PROJECT_ID": project["id"],
            "ARCHIVUM_REPO_ID": "github.com/hexera/project-a",
            "ARCHIVUM_CLIENT_ID": company["id"],
        }

        run_hook("start", url, company["token"], spool, transcript, extra_env=env)
        append_transcript(transcript, "user", "company text created after start")
        run_hook("stop", url, company["token"], spool, transcript, extra_env=env)

        assert [source["text"] for source in memory.sources(scope_id="company")] == ["user: company text created after start"]
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()


def materialize_main_hooks(tmp_path):
    root = tmp_path / "main-hooks"
    package = root / "archivum_v2"
    package.mkdir(parents=True)
    for name in ("__init__.py", "hooks.py", "redaction.py"):
        for ref in ("origin/main", "main", "HEAD^1"):
            result = subprocess.run(
                ["git", "show", f"{ref}:archivum_v2/{name}"],
                capture_output=True,
                text=True,
                cwd=Path(__file__).parents[1],
            )
            if result.returncode == 0:
                (package / name).write_text(result.stdout)
                break
        else:
            pytest.skip(f"could not read archivum_v2/{name} from main")
    return root


def run_materialized_hook(root, operation, url, token, spool, transcript, session="session", extra_env=None, check=True):
    env = {
        **os.environ,
        "ARCHIVUM_URL": url,
        "ARCHIVUM_TOKEN": token,
        "ARCHIVUM_SPOOL": str(spool),
        "PYTHONPATH": str(root),
        **(extra_env or {}),
    }
    event = {"transcript_path": str(transcript), "session_id": session, "cwd": str(transcript.parent)}
    return subprocess.run(
        [sys.executable, "-m", "archivum_v2.hooks", operation, "claude"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=check,
        env=env,
        cwd=root,
    )


def source_texts(memory):
    return [source["text"] for source in memory.sources()]


def legacy_cursor_key(transcript, session="session"):
    stat = transcript.stat()
    return hashlib.sha256(f"claude:{session}:{transcript.resolve()}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()


def seed_legacy_cursor(spool, transcript, offset, session="session"):
    with sqlite3.connect(spool) as database:
        database.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE cursors (key TEXT PRIMARY KEY, offset INTEGER NOT NULL, private_key_open INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE queue_destinations (external_id TEXT PRIMARY KEY, destination TEXT NOT NULL);
        """)
        database.execute("INSERT INTO settings VALUES ('machine', 'machine')")
        database.execute("INSERT INTO cursors VALUES (?, ?, 0)", (legacy_cursor_key(transcript, session), offset))


@pytest.mark.parametrize("case", [
    "interrupted_then_resumed",
    "start_hook_fires_again_mid_turn",
    "older_never_captured",
    "text_since_last_old_stop",
    "transcript_missing_at_start",
    "server_url_changed",
])
def test_private_hook_upgrade_keeps_main_private_capture_behaviour(case, tmp_path):
    main_root = materialize_main_hooks(tmp_path)

    def run_case(hook_runner, root, server_tmp):
        memory = Memory(server_tmp / "brain.sqlite")
        token = memory.issue_client("test owner", "owner")["token"]
        app = create_app(memory, lambda text, candidates: [])
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(10)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        try:
            url = f"http://127.0.0.1:{port}"
            spool = server_tmp / "spool.sqlite"
            transcript = server_tmp / "session.jsonl"
            start_output = ""
            if case == "interrupted_then_resumed":
                append_transcript(transcript, "user", "interrupted before stop")
                hook_runner(root, "start", url, token, spool, transcript)
                append_transcript(transcript, "user", "resumed after interruption")
                hook_runner(root, "stop", url, token, spool, transcript)
            elif case == "start_hook_fires_again_mid_turn":
                transcript.write_text("")
                hook_runner(root, "start", url, token, spool, transcript)
                append_transcript(transcript, "user", "text before compaction start")
                hook_runner(root, "start", url, token, spool, transcript)
                append_transcript(transcript, "user", "text after compaction start")
                hook_runner(root, "stop", url, token, spool, transcript)
            elif case == "older_never_captured":
                append_transcript(transcript, "user", "older never captured text")
                hook_runner(root, "start", url, token, spool, transcript)
                append_transcript(transcript, "user", "new text after resume")
                hook_runner(root, "stop", url, token, spool, transcript)
            elif case == "text_since_last_old_stop":
                append_transcript(transcript, "user", "already captured by old stop")
                offset = transcript.stat().st_size
                seed_legacy_cursor(spool, transcript, offset)
                append_transcript(transcript, "user", "text since last old stop")
                hook_runner(root, "start", url, token, spool, transcript)
                append_transcript(transcript, "user", "new text after resumed old stop")
                hook_runner(root, "stop", url, token, spool, transcript)
            elif case == "transcript_missing_at_start":
                result = hook_runner(root, "start", url, token, spool, transcript)
                start_output = result.stdout
                append_transcript(transcript, "user", "text after missing start")
                hook_runner(root, "stop", url, token, spool, transcript)
            elif case == "server_url_changed":
                append_transcript(transcript, "user", "text before url change")
                hook_runner(root, "stop", url, token, spool, transcript)
                changed_url = url.replace("127.0.0.1", "localhost")
                append_transcript(transcript, "user", "text after url change")
                result = hook_runner(root, "start", changed_url, token, spool, transcript)
                start_output = result.stdout
                hook_runner(root, "stop", changed_url, token, spool, transcript)
            return start_output, source_texts(memory)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            listener.close()
            assert not thread.is_alive()

    def run_main(root, operation, url, token, spool, transcript):
        return run_materialized_hook(root, operation, url, token, spool, transcript)

    def run_current(root, operation, url, token, spool, transcript):
        return run_hook(operation, url, token, spool, transcript)

    main_output, main_texts = run_case(run_main, main_root, tmp_path / "main")
    current_output, current_texts = run_case(run_current, Path(__file__).parents[1], tmp_path / "current")

    assert current_texts == main_texts
    if case in {"transcript_missing_at_start", "server_url_changed"}:
        assert current_output == main_output


def test_real_hook_continues_older_private_session_with_server_url(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    first = json.dumps({"type": "user", "message": {"role": "user", "content": "old private"}}) + "\n"
    transcript.write_text(first)
    stat = transcript.stat()
    key = hashlib.sha256(f"claude:session:{transcript.resolve()}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()
    spool = tmp_path / "spool.sqlite"
    with sqlite3.connect(spool) as database:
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

    run_hook("stop", url, token, spool, transcript)

    assert [source["text"] for source in memory.sources()] == ["user: new private"]


def test_paused_private_turn_interrupted_before_stop_is_skipped_after_restart(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "paused private secret"}}) + "\n")
    spool = tmp_path / "spool.sqlite"

    run_hook("start", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    run_hook("start", url, token, spool, transcript)
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "unpaused private fact"}}) + "\n")
    run_hook("stop", url, token, spool, transcript)

    stored = [source["text"] for source in memory.sources()]
    assert stored == ["user: unpaused private fact"]
    assert all("paused private secret" not in text for text in stored)


def test_first_unpaused_stop_after_pause_is_captured(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    spool = tmp_path / "spool.sqlite"

    run_hook("start", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    append_transcript(transcript, "user", "paused private discarded")
    run_hook("stop", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    append_transcript(transcript, "user", "first unpaused private kept")
    run_hook("stop", url, token, spool, transcript)

    stored = [source["text"] for source in memory.sources()]
    assert stored == ["user: first unpaused private kept"]
    assert all("paused private discarded" not in text for text in stored)


def test_paused_private_turn_with_late_transcript_is_skipped_after_restart(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    spool = tmp_path / "spool.sqlite"

    run_hook("start", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    append_transcript(transcript, "user", "late paused private secret")
    run_hook("start", url, token, spool, transcript)
    append_transcript(transcript, "user", "late unpaused private fact")
    run_hook("stop", url, token, spool, transcript)

    stored = [source["text"] for source in memory.sources()]
    assert stored == ["user: late unpaused private fact"]
    assert all("late paused private secret" not in text for text in stored)


def test_second_paused_private_turn_interrupted_after_finished_pause_is_skipped(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    spool = tmp_path / "spool.sqlite"

    run_hook("start", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    append_transcript(transcript, "user", "first finished paused private secret")
    run_hook("stop", url, token, spool, transcript, extra_env={"ARCHIVUM_OFF": "1"})
    append_transcript(transcript, "user", "second interrupted paused private secret")
    run_hook("start", url, token, spool, transcript)
    append_transcript(transcript, "user", "after second pause private fact")
    run_hook("stop", url, token, spool, transcript)

    stored = [source["text"] for source in memory.sources()]
    assert stored == ["user: after second pause private fact"]
    assert all("paused private secret" not in text for text in stored)


def test_stdio_mcp_round_trip(running_server):
    url, memory, extractor, token = running_server
    source = memory.capture("test", "synthetic", "I enjoy synthetic coffee")
    process_pending(memory, extractor)

    async def exercise():
        env = {**os.environ, "ARCHIVUM_URL": url, "ARCHIVUM_TOKEN": token}
        params = StdioServerParameters(command=sys.executable, args=["-m", "archivum_v2.mcp_server"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert {tool.name for tool in (await session.list_tools()).tools} == {"retain", "recall", "brief", "correct"}
                result = await session.call_tool("recall", {"query": "coffee"})
                assert not result.isError
                assert source in result.content[0].text

    asyncio.run(exercise())
