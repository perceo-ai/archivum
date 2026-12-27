import asyncio
import json
import sqlite3

from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending
from archivum_v2.hooks import Spool
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory


def texts(results):
    return [row["text"] for row in results]


def test_phase1_company_fact_cross_project_attribution_and_filter(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    memory.upsert_user("bob", "Bob")
    project_a = memory.upsert_project("project-a", "Project A")
    project_b = memory.upsert_project("project-b", "Project B")
    a_source = memory.capture("manual", "a", "A timeout", scope_id="company", author_id="alice", project_id=project_a["id"])
    memory.apply(a_source, [{"text": "Project A timeout is 30 seconds", "topic": "project:queue:timeout"}], scope_id="company")
    b_source = memory.capture("manual", "b", "B timeout", scope_id="company", author_id="bob", project_id=project_b["id"])
    memory.apply(b_source, [{"text": "Project B timeout is 90 seconds", "topic": "project:queue:timeout"}], scope_id="company")
    token = memory.issue_client("bob company", "agent", scope_id="company", user_id="bob")["token"]
    headers = {"Authorization": f"Bearer {token}"}

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        all_results = client.get("/v1/facts?q=timeout", headers=headers).json()
        narrowed = client.get(f"/v1/facts?q=timeout&project={project_b['slug']}", headers=headers).json()

    assert set(texts(all_results)) == {"Project A timeout is 30 seconds", "Project B timeout is 90 seconds"}
    by_text = {row["text"]: row for row in all_results}
    assert (by_text["Project A timeout is 30 seconds"]["author_id"], by_text["Project A timeout is 30 seconds"]["project_id"]) == ("alice", project_a["id"])
    assert (by_text["Project B timeout is 90 seconds"]["author_id"], by_text["Project B timeout is 90 seconds"]["project_id"]) == ("bob", project_b["id"])
    assert texts(narrowed) == ["Project B timeout is 90 seconds"]


def test_phase1_private_phrase_stays_private_across_http_and_mcp(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    private_source = memory.capture("manual", "private", "private phrase source")
    memory.apply(private_source, [{"text": "Private distinctive phrase is opal-sunrise", "topic": "project:shared:setting"}])
    company_source = memory.capture("manual", "company", "company phrase source", scope_id="company", author_id="alice")
    memory.apply(company_source, [{"text": "Company distinctive phrase is amber-sunset", "topic": "project:shared:setting"}], scope_id="company")
    private = memory.issue_client("private owner", "owner")
    company = memory.issue_client("company owner", "owner", scope_id="company", user_id="alice")
    private_headers = {"Authorization": f"Bearer {private['token']}"}
    company_headers = {"Authorization": f"Bearer {company['token']}"}
    app = create_app(memory, lambda text, candidates: [], worker=False)

    with TestClient(app) as client:
        assert texts(client.get("/v1/facts?q=opal", headers=private_headers).json()) == ["Private distinctive phrase is opal-sunrise"]
        assert client.get("/v1/facts?q=opal", headers=company_headers).json() == []
        assert "opal-sunrise" not in client.get("/v1/brief?q=distinctive", headers=company_headers).json()["text"]
        private_fact = client.get("/v1/facts?q=opal", headers=private_headers).json()[0]
        assert client.post(f"/v1/facts/{private_fact['id']}/correct", headers=company_headers, json={"text": "leak"}).status_code == 404
        assert client.delete(f"/v1/sources/{private_source}", headers=company_headers).status_code == 404
        memory.revoke_client(company["id"], scope_id="company")
        assert client.get("/v1/facts?q=amber", headers=company_headers).status_code == 401

        server = create_mcp("http://testserver", private["token"], client)

        async def recall_private():
            result = json.loads((await server.call_tool("recall", {"query": "opal"}))[0].text)
            return result["facts"]

        assert texts(asyncio.run(recall_private())) == ["Private distinctive phrase is opal-sunrise"]


def test_phase1_hook_safety_and_private_retain_still_work(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "Private only retain phrase"}}) + "\n")
    spool_path = tmp_path / "spool.sqlite"
    spool = Spool(spool_path)
    spool.capture("claude", "private-session", transcript)

    with sqlite3.connect(spool_path) as database:
        database.execute("INSERT INTO company_queue VALUES ('company-row', 'claude', 'Company queued phrase')")
        database.execute(
            "INSERT INTO queue_metadata VALUES ('company-row', 'company', 'project-a', 'github.com/hexera/project-a', 'company-client', 'session', NULL, 'session')"
        )
        database.execute("INSERT INTO queue_destinations VALUES ('company-row', 'https://test.example')")

    with sqlite3.connect(spool_path) as database:
        legacy_private_rows = [row[0] for row in database.execute("SELECT text FROM queue ORDER BY rowid")]
    assert legacy_private_rows == ["user: Private only retain phrase"]
    assert texts(spool.pending("https://test.example", scope_id="company", credential_id="company-client")) == ["Company queued phrase"]

    memory = Memory(tmp_path / "brain.sqlite")
    token = memory.issue_client("owner", "owner")["token"]
    app = create_app(memory, lambda text, candidates: [{"text": "The owner kept a private retain phrase"}], worker=False)
    with TestClient(app) as client:
        server = create_mcp("http://testserver", token, client)

        async def retain_and_recall():
            retained = json.loads((await server.call_tool("retain", {"text": "I kept a private retain phrase"}))[0].text)
            process_pending(memory, app.state.extractor)
            recalled = json.loads((await server.call_tool("recall", {"query": "retain phrase"}))[0].text)
            return retained, recalled

        retained, recalled = asyncio.run(retain_and_recall())
    assert retained["status"] == "pending"
    assert texts(recalled["facts"]) == ["The owner kept a private retain phrase"]
