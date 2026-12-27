"""Company text is stored only with a turn ticket the server issued when the turn started."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts

REPO = "github.com/hexera/project-a"
ROOT = Path(__file__).parents[1]


class World:
    def __init__(self, path, enabled=True):
        self.memory = Memory(path / "brain.sqlite")
        for user in ("alice", "bob"):
            self.memory.upsert_user(user, user.title())
        self.project = self.memory.upsert_project("project-a", "Project A")
        self.memory.upsert_project("project-b", "Project B")
        self.memory.map_repo(REPO, "project-a")
        self.memory.map_repo("github.com/hexera/project-b", "project-b")
        self.owner = self.memory.issue_client("owner", "owner")
        self.alice, self.bob = (
            self.memory.issue_client(user, "agent", scope_id="company", user_id=user) for user in ("alice", "bob")
        )
        self.start(enabled)

    def start(self, enabled=True, audiences=()):
        """A new server process on the same database."""
        self.app = create_app(self.memory, lambda text, candidates: [], worker=False, company_capture_enabled=enabled,
                              transcripts=Transcripts(self.memory, audiences))
        self.http = TestClient(self.app)

    def post(self, path, body, client):
        return self.http.post(path, json=body, headers={"Authorization": f"Bearer {client['token']}"})

    def session(self, client=None, **changes):
        return self.post("/v1/company/sessions", {"agent": "claude", "session_id": "s1", "repo_id": REPO, **changes}, client or self.alice)

    def turn(self, client=None, **changes):
        """A turn, in a session opened just now unless `session` is given."""
        if "session" not in changes:
            changes["session"] = self.session(client, **changes).json().get("session")
        return self.post("/v1/company/turns", {"agent": "claude", "session_id": "s1", "repo_id": REPO, **changes}, client or self.alice)

    def upload(self, turn, client=None, **changes):
        body = {"agent": "claude", "session_id": "s1", "repo_id": REPO, "scope_id": "company", "project_id": self.project["id"], "external_id": "x", "text": "company text", "turn": turn}
        return self.post("/v1/sources", {**body, **changes}, client or self.alice)

    def stored(self):
        return self.memory.sources(scope_id="company")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_company_text_with_a_turn_ticket_is_stored_with_server_side_identity(world):
    turn = world.turn().json()["turn"]
    response = world.upload(turn, client_id=world.bob["id"], project_id="forged", kind="page")
    assert response.status_code == 202
    [source] = world.stored()
    assert (source["author_id"], source["client_id"], source["project_id"], source["repo_id"], source["kind"]) == (
        "alice", world.alice["id"], world.project["id"], REPO, "session")


@pytest.mark.parametrize("turn", [None, "", "not-a-ticket", "a.b"])
def test_company_text_without_a_valid_ticket_is_refused(world, turn):
    assert world.upload(turn).status_code == 403
    assert world.stored() == []


def test_a_ticket_works_only_for_its_client_repo_session_and_agent(world):
    turn = world.turn().json()["turn"]
    assert world.upload(turn, client=world.bob).status_code == 403
    assert world.upload(turn, repo_id="github.com/hexera/project-b").status_code == 403
    assert world.upload(turn, session_id="other").status_code == 403
    assert world.upload(turn, agent="codex").status_code == 403
    assert world.stored() == []


def test_a_ticket_stores_one_source(world):
    turn = world.turn().json()["turn"]
    first = world.upload(turn)
    assert world.upload(turn, external_id="another").json()["id"] == first.json()["id"]
    assert world.upload(turn, external_id="third", text="different text").status_code == 409
    assert len(world.stored()) == 1


def test_a_tampered_ticket_is_refused(world):
    body, signature = world.turn().json()["turn"].split(".")
    other, _ = world.turn(client=world.bob).json()["turn"].split(".")
    assert world.upload(f"{other}.{signature}", client=world.bob).status_code == 403
    assert world.stored() == []


def test_a_ticket_expires(world, monkeypatch):
    turn = world.turn().json()["turn"]
    later = time.time() + 25 * 3600
    monkeypatch.setattr("archivum_v2.turns.time.time", lambda: later)
    assert world.upload(turn).status_code == 403


@pytest.mark.parametrize("change, undo", [
    (("/v1/company/capture-pause", {"paused": True}), ("/v1/company/capture-pause", {"paused": False})),
    (("/v1/company/users", {"handle": "alice", "display_name": "Alice", "state": "disabled"}),
     ("/v1/company/users", {"handle": "alice", "display_name": "Alice", "state": "active"})),
    (("/v1/company/repo-mappings", {"repo": REPO, "project": "project-b"}),
     ("/v1/company/repo-mappings", {"repo": REPO, "project": "project-a"})),
], ids=["pause", "disabled user", "moved repo"])
def test_a_policy_change_during_a_turn_drops_it_even_after_the_change_is_undone(world, change, undo):
    turn = world.turn().json()["turn"]
    assert world.post(*change, world.owner).status_code == 200
    assert world.upload(turn).status_code in (401, 403)
    assert world.post(*undo, world.owner).status_code == 200
    assert world.upload(turn).status_code == 403
    assert world.stored() == []
    assert world.upload(world.turn().json()["turn"]).status_code == 202


def test_a_session_opened_before_a_policy_change_gets_no_more_turns(world):
    opened = world.session().json()["session"]
    assert world.turn(session=opened).status_code == 200
    world.post("/v1/company/capture-pause", {"paused": True}, world.owner)
    world.post("/v1/company/capture-pause", {"paused": False}, world.owner)
    assert world.turn(session=opened).status_code == 403
    assert world.turn().status_code == 200


def test_a_turn_needs_a_ticket_from_its_own_session(world):
    opened = world.session().json()["session"]
    for wrong in ({"session": None}, {"session": "forged.ticket"}, {"session": opened, "session_id": "other"}, {"session": opened, "agent": "codex"},
                  {"session": opened, "repo_id": "github.com/hexera/project-b"}, {"session": opened, "client": world.bob},
                  {"session": world.turn(session=opened).json()["turn"]}):
        assert world.turn(**wrong).status_code == 403


def test_a_session_ticket_does_not_allow_an_upload(world):
    assert world.upload(world.session().json()["session"]).status_code == 403
    assert world.stored() == []


def test_a_session_can_last_longer_than_a_turn(world, monkeypatch):
    opened, later = world.session().json()["session"], time.time() + 25 * 3600
    monkeypatch.setattr("archivum_v2.turns.time.time", lambda: later)
    assert world.turn(session=opened).status_code == 200


def test_adding_an_unrelated_mapping_keeps_open_turns(world):
    turn = world.turn().json()["turn"]
    world.post("/v1/company/repo-mappings", {"repo": "github.com/hexera/new", "project": "project-b"}, world.owner)
    world.post("/v1/company/repo-mappings", {"repo": REPO, "project": "project-a"}, world.owner)
    assert world.upload(turn).status_code == 202


def test_a_server_restart_drops_open_turns(world):
    turn = world.turn().json()["turn"]
    world.start()
    assert world.upload(turn).status_code == 403


def test_no_ticket_is_issued_unless_policy_allows_capture(world):
    opened = world.session().json()["session"]

    def refused(**changes):
        return world.session(**changes).status_code == world.turn(session=opened, **changes).status_code == 403
    assert refused(repo_id="github.com/alice/diary")
    assert refused(repo_id="project-a")  # a bare name is not a checkout's identity
    assert refused(client=world.owner)
    world.post("/v1/company/capture-pause", {"paused": True}, world.owner)
    assert refused()
    world.post("/v1/company/capture-pause", {"paused": False}, world.owner)
    world.start(enabled=False)
    assert refused()


AT = "2099-01-01T10:00:00Z"
TURN_TEXT = f"[{AT}] user: fix the lock\n\n[{AT}] assistant: a timeout fixes it"
CHUNKS = [{"role": "user", "at": AT, "text": "fix the lock"}, {"role": "assistant", "at": AT, "text": "a timeout fixes it"}]


def test_search_text_that_repeats_the_turn_is_stored(world):
    world.start(audiences=("company",))
    Transcripts(world.memory, ("company",)).consent("alice")
    assert world.upload(world.turn().json()["turn"], text=TURN_TEXT, chunks=CHUNKS).status_code == 202
    with world.memory.connect() as database:
        assert [tuple(row) for row in database.execute("SELECT scope_id, role, text FROM source_chunks ORDER BY id")] == [
            ("company", "user", "fix the lock"), ("company", "assistant", "a timeout fixes it")]


@pytest.mark.parametrize("audiences", [(), ("company",)])
@pytest.mark.parametrize("chunks", [
    [*CHUNKS, {"role": "error", "at": AT, "text": "a tool failed"}],
    [CHUNKS[0], {**CHUNKS[1], "text": "something else"}],
    [CHUNKS[0], {**CHUNKS[1], "at": "2099-01-02T10:00:00Z"}],
    [CHUNKS[0], {**CHUNKS[1], "role": "user"}],
    CHUNKS[:1],
    [*CHUNKS, {"role": "user", "at": AT, "text": "one more"}],
])
def test_search_text_that_differs_from_the_turn_is_refused(world, chunks, audiences):
    world.start(audiences=audiences)
    turn = world.turn().json()["turn"]
    assert world.upload(turn, text=TURN_TEXT, chunks=chunks).status_code == 422
    assert world.stored() == []


def test_a_tool_error_is_refused_even_when_the_text_repeats_it(world):
    error = {"role": "error", "at": AT, "text": "a tool failed"}
    assert world.upload(world.turn().json()["turn"], text=f"[{AT}] error: a tool failed", chunks=[error]).status_code == 422


def test_a_private_client_cannot_forge_the_client_id_of_its_sources(world):
    response = world.post("/v1/sources", {"agent": "claude", "external_id": "p", "text": "private text", "client_id": world.bob["id"]}, world.owner)
    assert response.status_code == 202
    assert world.memory.source(response.json()["id"])["client_id"] == world.owner["id"]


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


@pytest.mark.parametrize("commit", ["3b8eaf3", "e19aa92"])
def test_released_hooks_with_company_settings_store_nothing(world, tmp_path, commit):
    package = old_package(tmp_path, commit)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(world.app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    diary = tmp_path / "diary"
    diary.mkdir()
    transcript = tmp_path / "t.jsonl"
    transcript.touch()
    env = {**os.environ, "PYTHONPATH": str(package), "ARCHIVUM_URL": f"http://127.0.0.1:{listener.getsockname()[1]}",
           "ARCHIVUM_TOKEN": world.alice["token"], "ARCHIVUM_SPOOL": str(tmp_path / "spool.sqlite"), "ARCHIVUM_SCOPE": "company",
           "ARCHIVUM_COMPANY_CAPTURE": "1", "ARCHIVUM_PROJECT_ID": world.project["id"], "ARCHIVUM_REPO_ID": REPO,
           "ARCHIVUM_CLIENT_ID": world.alice["id"]}

    def hook(operation):
        event = json.dumps({"session_id": "s1", "transcript_path": str(transcript), "cwd": str(diary)})
        return subprocess.run([sys.executable, "-m", "archivum_v2.hooks", operation, "claude"], input=event, env=env, cwd=diary,
                              capture_output=True, text=True, check=True)
    try:
        hook("start")
        with transcript.open("a") as stream:
            stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "private diary text"}}) + "\n")
        assert "HTTPStatusError" in hook("stop").stderr  # it reached the server and was refused
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
    assert world.stored() == []
