"""A synthetic company: real hooks, checkouts and transcripts against a real server on localhost."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import uvicorn

from archivum_v2.api import create_app
from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts

ROOT = Path(__file__).parents[1]


@contextmanager
def serving(app, url=None):
    """Serve `app` on a free local port, or again at an earlier `url`; yields its URL."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", int(url.rsplit(":", 1)[1]) if url else 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def checkout(path, remote):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


class Company:
    """Alice and Bob, projects a and b with a checkout each, and Alice's personal diary checkout."""

    def __init__(self, path, url=None):
        self.path, self.url = path, url
        self.memory = Memory(path / "brain.sqlite")
        self.transcripts = Transcripts(self.memory, ("company",))
        self.owner = self.memory.issue_client("owner", "owner")
        for user in ("alice", "bob"):
            self.memory.upsert_user(user, user.title())
            self.transcripts.consent(user)
        self.projects, self.repos = {}, {}
        for name in ("a", "b"):
            self.projects[name] = self.memory.upsert_project(f"project-{name}", f"Project {name.upper()}")["id"]
            self.memory.map_repo(f"github.com/hexera/project-{name}", f"project-{name}")
            self.repos[name] = checkout(path / f"project-{name}", f"git@github.com:hexera/project-{name}.git")
        self.diary = checkout(path / "diary", "git@github.com:alice/diary.git")
        self.clients = {user: self.memory.issue_client(user, "agent", scope_id="company", user_id=user) for user in ("alice", "bob")}

    def app(self, extractor=lambda text, candidates: [], **options):
        return create_app(self.memory, extractor, worker=False, **{"company_capture_enabled": True, "transcripts": self.transcripts, **options})

    def admin(self, path, body):
        response = httpx.post(self.url + path, json=body, headers={"Authorization": f"Bearer {self.owner['token']}"})
        response.raise_for_status()
        return response.json()

    def pause(self, paused):
        self.admin("/v1/company/capture-pause", {"paused": paused})

    def stored(self):
        """Company source texts, oldest first."""
        return [source["text"] for source in reversed(self.memory.sources(scope_id="company"))]

    def searchable(self):
        """Every company message that session search holds: author, role and text."""
        with self.memory.connect() as database:
            return [tuple(row) for row in database.execute(
                "SELECT t.author_id, k.role, k.text FROM source_chunks k JOIN transcript_sources t ON t.source_id = k.source_id "
                "WHERE k.scope_id = 'company' ORDER BY k.id")]


class Session:
    """One agent session. Hooks run as the installed command does: a new process per event."""

    def __init__(self, company, name="s1", user="alice", project="a", agent="claude"):
        self.company, self.name, self.agent = company, name, agent
        self.cwd = company.repos[project]
        self.file = company.path / f"{name}.jsonl"
        self.env = {
            "ARCHIVUM_URL": company.url, "ARCHIVUM_TOKEN": company.clients[user]["token"], "ARCHIVUM_SCOPE": "company",
            "ARCHIVUM_COMPANY_CAPTURE": "1", "ARCHIVUM_REPO_ID": f"github.com/hexera/project-{project}",
            "ARCHIVUM_SPOOL": str(company.path / f"{user}-spool" / "spool.sqlite"),
        }

    def private(self):
        """The environment of the owner's private agent on the same machine."""
        return {"ARCHIVUM_TOKEN": self.company.owner["token"], "ARCHIVUM_SCOPE": "private:owner", "ARCHIVUM_COMPANY_CAPTURE": "", "ARCHIVUM_REPO_ID": ""}

    def hook(self, operation, cwd=None, env=None, check=True, **event):
        base = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_")}
        body = {"session_id": self.name, "transcript_path": str(self.file), "cwd": str(cwd or self.cwd), **event}
        return subprocess.run([sys.executable, "-m", "archivum_v2.hooks", operation, self.agent], input=json.dumps(body), text=True,
                              capture_output=True, check=check, cwd=ROOT, env={**base, **self.env, **(env or {})})

    def append(self, record, at=None):
        when = (at or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
        with self.file.open("a") as stream:
            stream.write(json.dumps({"timestamp": when, **record}) + "\n")

    def write(self, text, role="user", cwd=None, at=None, **fields):
        """Append one message the way the installed agents were seen to write it (Claude Code 2.1.358, Codex 0.155.1)."""
        if self.agent == "codex":
            kind = {"content_item_kinds": [fields.get("kind", "user.text")]} if role == "user" else {}
            return self.append({"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                "internal_chat_message_metadata_passthrough": {"turn_id": "t", **kind}}}, at)
        author = {"origin": {"kind": "human"}, "promptSource": "typed"} if role == "user" else {}
        self.append({"type": role, "message": {"role": role, "content": text}, "sessionId": self.name, "cwd": str(cwd or self.cwd),
                     **author, **fields}, at)

    def start(self, source="startup", **options):
        return self.hook("start", source=source, **options)

    def open(self):
        """A new session after its opening turn, which is never shared."""
        if self.agent == "codex":  # its transcript exists before the hook runs, instructions included
            self.append({"type": "session_meta", "payload": {"cwd": str(self.cwd)}})
            self.write("my personal instructions", kind="agents_md.instructions")
        self.start()
        self.turn("opening question", reply="opening answer")
        return self

    def turn(self, text, reply=None, cwd=None, env=None):
        self.hook("prompt", cwd=cwd, env=env)
        self.write(text, cwd=cwd)
        if reply:
            self.write(reply, role="assistant", cwd=cwd)
        return self.hook("stop", cwd=cwd, env=env, last_assistant_message=reply)


def long_ago():
    return datetime.now(timezone.utc) - timedelta(days=1)


class FakeProvider:
    """A chat-completions endpoint on localhost. `reply(source_text)` returns the facts to extract.

    The owner's own texts, which come without a source context, are answered in the short format."""

    def __init__(self, reply):
        self.requests, provider = [], self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.requests.append(body)
                asked, _ = json.JSONDecoder().raw_decode(body["messages"][1]["content"])
                facts = {"facts": reply(asked["source"]) if "source" in asked else []}
                if "source_context" not in asked:
                    facts = {"facts": [{"f": fact["text"], "t": fact.get("topic"), "d": fact.get("occurred_at")} for fact in facts["facts"]]}
                answer = json.dumps({"choices": [{"message": {"content": json.dumps(facts)}}]}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def old_package(path, commit):
    """The package as it was at `commit`, read from Git history."""
    if subprocess.run(["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], capture_output=True, cwd=ROOT).returncode:
        subprocess.run(["git", "fetch", "--depth=200", "origin", "main"], check=True, capture_output=True, cwd=ROOT)
    archive = path / f"{commit}.tar"
    subprocess.run(["git", "archive", "-o", str(archive), commit, "archivum_v2"], check=True, cwd=ROOT)
    target = path / commit
    target.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(target)], check=True)
    return target
