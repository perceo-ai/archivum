"""Phase 3's "Ship when" line, end to end.

A live server, the shipped vault template in real throwaway Git repositories, the scripts as
separate processes, and Bob's agent on the stdio MCP adapter. Synthetic data only.
"""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from archivum_v2 import vault
from archivum_v2.api import create_app
from archivum_v2.memory import Memory

ROOT = Path(__file__).parents[1]
DECISION = "---\nproject: billing\n---\n# Retry failed invoices\n\nInvoice jobs follow [[patterns/queue-retry]].\n"
PATTERN = "# Queue retry\n\nBack off with jitter.\n\n## When not to reuse\n\nPayments that are not idempotent.\n"


@pytest.fixture
def server(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    for handle in ("alice", "bob"):
        memory.upsert_user(handle, handle.title())
    for slug in ("billing", "search"):
        memory.upsert_project(slug, slug.title())
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    app = create_app(memory, lambda text, candidates: [], worker=False, vault={"private", "company"})
    running = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=running.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not running.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert running.started
    yield SimpleNamespace(memory=memory, url=f"http://127.0.0.1:{listener.getsockname()[1]}")
    running.should_exit = True
    thread.join(timeout=10)
    listener.close()


def git(repo, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-c", "user.name=Alice Author", "-c", "user.email=alice@example.invalid", *args],
                          cwd=repo, env=env, capture_output=True, text=True, check=True).stdout.strip()


def new_vault(path, namespace):
    shutil.copytree(ROOT / "vault-template", path)
    (path / ".archivum-vault.json").write_text(json.dumps({"namespace": namespace}))
    git(path, "init", "-q", "-b", "main")
    return path


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    return git(repo, "rev-parse", "HEAD")


def script(name, server, token, repo):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / name), "--repo", str(repo), "--url", server.url],
                          env={**os.environ, "ARCHIVUM_TOKEN": token}, capture_output=True, text=True)


def recall(server, token, *queries):
    async def ask():
        parameters = StdioServerParameters(command=sys.executable, args=["-m", "archivum_v2.mcp_server"], cwd=str(ROOT),
                                           env={**os.environ, "ARCHIVUM_URL": server.url, "ARCHIVUM_TOKEN": token})
        async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return [json.loads((await session.call_tool("recall", {"query": query})).content[0].text) for query in queries]
    return asyncio.run(ask())


def test_ship_when(server, tmp_path):
    memory = server.memory
    team, personal = new_vault(tmp_path / "hexera-brain", "hexera-brain"), new_vault(tmp_path / "notes", "owner-notes")
    team_sync = vault.issue_sync_client(memory, "hexera-brain", "company", "alice")["token"]
    personal_sync = vault.issue_sync_client(memory, "owner-notes", "private:owner")["token"]
    bob, owner = memory.issue_client("bob's agent", "agent", scope_id="company", user_id="bob"), memory.issue_client("owner's agent", "agent")
    for client, scope_id, permission in ((bob, "company", "pages"), (bob, "company", "sessions"), (owner, "private:owner", "pages")):  # the owner's approval
        assert memory.set_permission(client["id"], permission, True, scope_id=scope_id)
    bob, owner = bob["token"], owner["token"]

    # A decision page in project billing links to a reusable pattern.
    (team / "decisions" / "retry-failed-invoices.md").write_text(DECISION)
    (team / "patterns" / "queue-retry.md").write_text(PATTERN)
    first = commit(team)
    done = script("sync_vault.py", server, team_sync, team)
    assert done.returncode == 0 and "2 updated" in done.stdout, done.stdout + done.stderr

    # A private note has the same path and title, and there is a private open problem.
    (personal / "patterns" / "queue-retry.md").write_text("---\nscope: company\n---\n# Queue retry\n\nmarmalade jitter, see [[retry-failed-invoices]]\n")
    commit(personal)
    assert script("sync_vault.py", server, personal_sync, personal).returncode == 0
    private = memory.capture("test", "p", "synthetic", project_id=memory.project("billing")["id"])
    memory.apply(private, [{"text": "marmalade invoices are stuck", "kind": "problem", "status": "open"}])
    shared = memory.capture("test", "c", "synthetic", scope_id="company", author_id="alice", project_id=memory.project("billing")["id"])
    memory.apply(shared, [{"text": "Invoices time out under load", "kind": "problem", "status": "open"}])

    # Bob, who works on search, finds the decision, follows it to the pattern, and sees where both came from.
    invoices, jitter, idempotent, marmalade = recall(server, bob, "invoice jobs", "jitter", "idempotent", "marmalade")
    decision = invoices["pages"][0]
    assert (decision["title"], decision["project"], decision["revision"]) == ("Retry failed invoices", "billing", first)
    assert decision["links"] == [{"path": "patterns/queue-retry.md", "title": "Queue retry"}]
    assert [(hit["path"], hit["text"]) for hit in jitter["pages"]] == [("patterns/queue-retry.md", "Back off with jitter.")]
    assert idempotent["pages"][0]["heading"] == "Queue retry > When not to reuse"
    # The private note stays out of company results, and its owner can still find it.
    assert "marmalade" not in json.dumps([invoices, jitter, idempotent, marmalade]) and "pages" not in marmalade
    assert recall(server, owner, "marmalade")[0]["pages"][0]["namespace"] == "owner-notes"

    # The export holds the company problem and nothing private.
    exported = script("export_vault.py", server, bob, team)
    assert exported.returncode == 0, exported.stderr
    files = {path.name: path.read_text() for path in (team / "_generated").rglob("*.md")}
    assert "Invoices time out under load" in files["open-problems.md"] and "marmalade" not in json.dumps(files)

    # An edit and a rename arrive together; the committed export is not imported back.
    git(team, "mv", "patterns/queue-retry.md", "patterns/backoff.md")
    (team / "patterns" / "backoff.md").write_text(PATTERN.replace("jitter", "a dead letter queue"))
    (team / "decisions" / "retry-failed-invoices.md").write_text(DECISION.replace("queue-retry", "backoff"))
    second = commit(team)
    done = script("sync_vault.py", server, team_sync, team)
    assert "2 updated, 1 deleted" in done.stdout, done.stdout + done.stderr
    jitter, letter, invoices, load = recall(server, bob, "jitter", "dead letter", "invoice jobs", "load")
    assert "pages" not in jitter and "pages" not in load
    assert (letter["pages"][0]["path"], letter["pages"][0]["revision"]) == ("patterns/backoff.md", second)
    assert invoices["pages"][0]["links"] == [{"path": "patterns/backoff.md", "title": "Queue retry"}]

    # A deleted page is gone from results and from links.
    git(team, "rm", "-q", "patterns/backoff.md")
    commit(team)
    assert "1 deleted" in script("sync_vault.py", server, team_sync, team).stdout
    letter, invoices = recall(server, bob, "dead letter", "invoice jobs")
    assert "pages" not in letter and invoices["pages"][0]["links"] == []
