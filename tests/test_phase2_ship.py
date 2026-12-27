"""Phase 2's ship line: Bob, in another project, finds what Alice and her agent said about an earlier
error, while private, paused, legacy and not-agreed text, and tool output, never reaches hits, counts,
excerpts or recent work.

Alice's company session and the owner's private one both go through the real hook process and over
HTTP to a live server, whose company capture is switched on for this test only.
"""
import asyncio
import json
import re
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory
from archivum_v2.records import Records
from archivum_v2.transcripts import Transcripts

from company_world import Session
from test_oauth import PUBLIC, approve, call, payload, register
from test_session_capture import Rig, say, tool_result

COMPANY = "company"
SECRET = "sk-ant-" + "q1w2e3r4" * 4


def session(rig, client, name):
    """An agent session of Alice's, on a machine with company sharing and session search on."""
    company = SimpleNamespace(path=rig.root, url=rig.url, repos={"queue": rig.checkout}, clients={"alice": client})
    opened = Session(company, name=name, project="queue")
    opened.env.update(ARCHIVUM_REPO_ID="github.com/hexera/queue", ARCHIVUM_SESSION_SEARCH="1")
    return opened


def scenario(root, forbidden):
    """Everything Bob can read, as text. With `forbidden`, content he must never see is added around it."""
    root.mkdir()
    rig = Rig(root, audiences=("private", COMPANY), company_capture_enabled=True)
    subprocess.run(["git", "-C", str(rig.checkout), "remote", "set-url", "origin", "git@github.com:Hexera/queue.git"], check=True)
    memory, on = rig.memory, rig.transcripts
    for handle in ("alice", "bob", "carol"):
        memory.upsert_user(handle, handle.title())
    queue, billing = memory.upsert_project("queue", "Queue"), memory.upsert_project("billing", "Billing")
    memory.map_repo("github.com/hexera/queue", "queue")
    memory.map_repo("github.com/hexera/billing", "billing")
    alice = memory.issue_client("alice", "agent", scope_id=COMPANY, user_id="alice")
    bob = memory.issue_client("bob", "agent", scope_id=COMPANY, user_id="bob")
    memory.set_permission(bob["id"], "sessions", True, scope_id=COMPANY)
    bob = bob["token"]
    company_owner = memory.issue_client("bob's own", "owner", scope_id=COMPANY, user_id="bob")["token"]
    records = Records(memory, on)
    canary = "OperationalError database locked canary"

    def direct(key, author, scope=COMPANY, **meta):
        chunks = [{"role": role, "text": f"{canary} {key}", "at": datetime.now(timezone.utc).isoformat()} for role in ("user", "error")]
        memory.capture("claude", key, f"user: {canary} {key}", scope_id=scope, author_id=author, session_id=key, repo_id="github.com/hexera/queue",
                       on_insert=on.recorder(chunks, scope), **meta)

    try:
        if forbidden:
            direct("legacy-before-agreement", "alice", project_id=queue["id"])
            direct("carol-never-agreed", "carol", project_id=queue["id"])
        on.consent("alice")
        on.consent("bob")
        off = {"ARCHIVUM_OFF": "1"}
        if forbidden:
            paused = session(rig, alice, "a0")
            paused.start(env=off)
            paused.turn(f"{canary} paused", reply=f"{canary} paused answer", env=off)
            paused.turn(f"{canary} after a paused start", reply=f"{canary} answer")
        shared = session(rig, alice, "a1")
        shared.start()
        shared.turn(f"{canary} opening question" if forbidden else "opening question", reply="opening answer")  # never shared
        shared.hook("prompt")
        shared.write(f"Fix the stuck queue worker, key {SECRET}")
        tool_result(shared.file, f"{canary} tool error {SECRET}")
        tool_result(shared.file, f"{canary} successful output", is_error=False)
        answer = "OperationalError: a busy timeout fixes the locked database"
        shared.write(answer, role="assistant")
        shared.hook("stop", last_assistant_message=answer)
        if forbidden:
            shared.turn(f"{canary} paused later", reply=f"{canary} answer", env=off)
            shared.turn(f"{canary} after the pause", reply=f"{canary} answer")
        with memory.connect() as database:
            uploaded = [tuple(row) for row in database.execute(
                "SELECT scope_id, author_id, client_id, project_id, repo_id FROM sources WHERE session_id LIKE 'a_'")]
        assert uploaded == [(COMPANY, "alice", alice["id"], queue["id"], "github.com/hexera/queue")]
        problem = records.add_problem("Queue worker sees database locked errors under load", project="queue", scope_id=COMPANY, author_id="alice")
        records.add_fix("Set a busy timeout on every connection", problem_id=problem["id"], confirmed=True, scope_id=COMPANY, author_id="alice")
        records.add_problem("Billing worker sees database locked errors under load", project="billing", scope_id=COMPANY, author_id="bob")
        if forbidden:
            rig.hook("start")
            say(rig.transcript, "user", f"{canary} private session")
            tool_result(rig.transcript, f"{canary} private error")
            rig.hook("stop")
            assert "private error" in str(on.search("canary"))  # the owner does find it
            own = records.add_problem(f"Queue worker sees database locked errors under load {canary}", project="queue")
            records.add_fix(f"{canary} private fix", problem_id=own["id"])

        seen = {}
        app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=on)
        with TestClient(app, base_url=PUBLIC) as client:
            headers = {"Authorization": f"Bearer {bob}"}

            def get(path):
                response = client.get(path, headers=headers)
                assert response.status_code == 200, response.text
                return response.json()

            seen["search"] = get("/v1/search?q=OperationalError locked database canary&limit=50")
            seen["filtered"] = get("/v1/search?q=OperationalError&project=queue&author=alice&since=2020-01-01")
            seen["other project"] = get("/v1/search?q=OperationalError&project=billing")
            seen["windows"] = [get(f"/v1/sessions/{hit['id']}?before=20&after=20") for hit in seen["search"]]
            seen["briefs"] = [get(f"/v1/brief?repo={name}")["text"] for name in ("queue", "billing")]
            seen["problems"] = get("/v1/problems")
            seen["facts"] = [get(f"/v1/facts?q={q}&limit=100") for q in ("canary", "")]
            seen["entities"] = get("/v1/entities")

            async def stdio():
                server = create_mcp(PUBLIC, bob, client, session_search=True)
                return [json.loads((await server.call_tool(name, arguments))[0].text) for name, arguments in (
                    ("search", {"query": "OperationalError canary"}), ("problems", {}), ("brief", {"repo": "queue"}))]

            seen["stdio"] = asyncio.run(stdio())
            token = approve(client, company_owner, register(client), permission="sessions")["access_token"]
            seen["remote"] = [payload(call(client, token, name, arguments)) for name, arguments in (
                ("search", {"query": "OperationalError canary"}), ("problems", {}), ("brief", {"repo": "queue"}))]
        with memory.connect() as database:
            company_chunks = [row[0] for row in database.execute("SELECT text FROM source_chunks WHERE scope_id = ?", (COMPANY,))]
        return seen, company_chunks
    finally:
        rig.close()


def without_ids_and_times(value):
    if isinstance(value, dict):
        return {key: without_ids_and_times(item) for key, item in value.items()
                if key not in ("id", "at", "recorded_at", "occurred_at", "fix_id", "source_id", "source_ids", "external_id", "project_id")}
    if isinstance(value, str):
        return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+\+00:00", "<time>", value)
    return [without_ids_and_times(item) for item in value] if isinstance(value, list) else value


@pytest.fixture(scope="module")
def views(tmp_path_factory):
    root = tmp_path_factory.mktemp("ship")
    return scenario(root / "clean", False), scenario(root / "mixed", True)


def test_bob_finds_alices_redacted_turn_from_another_project(views):
    seen, _ = views[1]
    answer = next(hit for hit in seen["search"] if hit["role"] == "assistant")
    assert "locked" in answer["excerpt"]
    assert (answer["author"], answer["project"], answer["trust"]) == ("alice", "queue", "untrusted")
    window = seen["windows"][0]
    assert [item["role"] for item in window["chunks"]] == ["user", "assistant"]
    assert "busy timeout" in window["chunks"][1]["text"]
    assert seen["other project"] == [] and len(seen["filtered"]) == 1
    assert "- alice (claude, " in seen["briefs"][0] and "Fix the stuck queue worker" in seen["briefs"][0]
    assert "similar fix in queue: Set a busy timeout" in seen["briefs"][1]


def test_forbidden_text_and_secrets_reach_nothing_bob_reads(views):
    for seen, stored in views:
        everything = json.dumps(seen) + json.dumps(stored)
        assert "canary" not in everything.lower() and SECRET not in everything and "carol" not in everything


def test_forbidden_text_changes_no_result_order_count_or_excerpt(views):
    (clean, _), (mixed, _) = views
    assert without_ids_and_times(mixed) == without_ids_and_times(clean)
