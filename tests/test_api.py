from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending, worker_cycle
from archivum_v2.memory import Memory


def setup_app(memory, extractor):
    token = memory.issue_client("test owner", "owner")["token"]
    return create_app(memory, extractor, worker=False), {"Authorization": f"Bearer {token}"}


def test_authenticated_capture_extraction_and_brief(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    app, headers = setup_app(memory, lambda text, candidates: [{"text": "Owner builds Archivum"}])
    with TestClient(app) as client:
        assert client.get("/v1/facts").status_code == 401
        response = client.post("/v1/sources", headers=headers, json={"agent": "codex", "external_id": "device/session/1", "text": "I build Archivum"})
        assert response.status_code == 202
        assert response.json()["status"] == "pending"
        assert client.get("/v1/facts?q=Archivum", headers=headers).json() == []
        process_pending(memory, app.state.extractor)
        fact = client.get("/v1/facts?q=Archivum", headers=headers).json()[0]
        assert fact["text"] == "Owner builds Archivum"
        assert fact["source_id"] == response.json()["id"]
        assert "Owner builds Archivum" in client.get("/v1/brief", headers=headers).json()["text"]
        assert client.post(f"/v1/facts/{fact['id']}/correct", headers=headers, json={"text": "Owner maintains Archivum"}).status_code == 200
        assert len(client.get("/v1/history", headers=headers).json()) == 2


def test_api_reads_and_writes_use_the_authenticated_clients_scope(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    private_token = memory.issue_client("private owner", "owner")["token"]
    company_token = memory.issue_client("company agent", "agent", scope_id="company")["token"]
    private_headers = {"Authorization": f"Bearer {private_token}"}
    company_headers = {"Authorization": f"Bearer {company_token}"}

    private = memory.capture("manual", "private", "Private launch code")
    memory.apply(private, [{"text": "Private launch phrase is bluebird"}])
    app = create_app(memory, lambda text, candidates: [{"text": "Company launch phrase is falcon"}], worker=False)
    with TestClient(app) as client:
        response = client.post(
            "/v1/sources",
            headers=company_headers,
            json={"agent": "codex", "external_id": "session/1", "text": "Company launch code"},
        )
        assert response.status_code == 403
        company = memory.capture("manual", "company", "Company launch code", scope_id="company")
        memory.apply(company, [{"text": "Company launch phrase is falcon"}], scope_id="company")

        assert client.get("/v1/facts?q=bluebird", headers=company_headers).json() == []
        assert client.get("/v1/facts?q=falcon", headers=private_headers).json() == []
        assert client.get("/v1/facts?q=falcon", headers=company_headers).json()[0]["text"] == "Company launch phrase is falcon"
        assert "bluebird" not in client.get("/v1/brief?q=launch", headers=company_headers).json()["text"]


def test_capture_scope_metadata_comes_from_credential(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    project = memory.upsert_project("project-a", "Project A")
    company = memory.issue_client("company", "owner", scope_id="company", user_id="alice")
    headers = {"Authorization": f"Bearer {company['token']}"}
    payload = {
        "agent": "codex",
        "external_id": "session",
        "text": "Company-scoped fact",
        "scope_id": "company",
        "project_id": project["id"],
        "repo_id": "github.com/hexera/project-a",
        "session_id": "session",
        "branch": "main",
    }
    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        assert client.post("/v1/sources", headers=headers, json={**payload, "scope_id": "private:owner"}).status_code == 403
        response = client.post("/v1/sources", headers=headers, json=payload)
        assert response.status_code == 403

    assert memory.sources(scope_id="company") == []


def test_enabled_company_capture_requires_registered_repo_policy(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    project = memory.upsert_project("project-a", "Project A")
    memory.map_repo("git@github.com:hexera/project-a.git", project["id"])
    company = memory.issue_client("company", "agent", scope_id="company", user_id="alice")
    headers = {"Authorization": f"Bearer {company['token']}"}
    payload = {
        "agent": "codex",
        "external_id": "session",
        "text": "Company-scoped fact",
        "scope_id": "company",
        "project_id": project["id"],
        "repo_id": "https://github.com/hexera/project-a",
        "session_id": "session",
        "branch": "main",
    }
    app = create_app(memory, lambda text, candidates: [], worker=False, company_capture_enabled=True)
    with TestClient(app) as client:
        session = client.post("/v1/company/sessions", headers=headers, json=payload).json()["session"]
        turn = client.post("/v1/company/turns", headers=headers, json={**payload, "session": session}).json()["turn"]
        response = client.post("/v1/sources", headers=headers, json={**payload, "turn": turn})
        assert response.status_code == 202
        mismatched = client.post(
            "/v1/sources",
            headers=headers,
            json={**payload, "turn": turn, "repo_id": "github.com/hexera/other"},
        )
        assert mismatched.status_code == 403

    sources = memory.sources(scope_id="company")
    assert [source["text"] for source in sources] == ["Company-scoped fact"]
    assert sources[0]["author_id"] == "alice"
    assert sources[0]["client_id"] == company["id"]
    assert sources[0]["project_id"] == project["id"]
    assert sources[0]["repo_id"] == "github.com/hexera/project-a"
    assert all("other" not in source["text"] for source in sources)


def test_process_pending_does_not_pass_source_context_for_private_sources(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture(
        "codex",
        "session/1",
        "I prefer small reviewable changes",
        author_id="owner",
    )

    class ContextAwareExtractor:
        def with_context(self, source_context):
            raise AssertionError(f"private source reached context path: {source_context}")

        def __call__(self, text, candidates):
            return [{"text": "The owner prefers small reviewable changes", "topic": "owner:review-style"}]

    process_pending(memory, ContextAwareExtractor())
    facts = memory.recall("reviewable")
    assert memory.source_status(source) == "done"
    assert [fact["text"] for fact in facts] == ["The owner prefers small reviewable changes"]


def test_company_brief_does_not_reuse_private_entity_summary(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_token = memory.issue_client("company agent", "agent", scope_id="company")["token"]
    company_headers = {"Authorization": f"Bearer {company_token}"}

    private = memory.capture("manual", "private", "Private Archivum note")
    memory.apply(private, [{"text": "Private Archivum codename is bluebird", "topic": "project:archivum:name"}])
    private_fact = memory.recall("bluebird")[0]["id"]
    memory.store_summary("project:archivum", "Private summary mentions bluebird", [private_fact])
    company = memory.capture("manual", "company", "Company Archivum note", scope_id="company")
    memory.apply(company, [{"text": "Company Archivum codename is falcon", "topic": "project:archivum:name"}], scope_id="company")

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        text = client.get("/v1/brief?repo=archivum", headers=company_headers).json()["text"]
        assert "falcon" in text
        assert "bluebird" not in text


def test_company_entity_detail_hides_private_operational_fields(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_token = memory.issue_client("company agent", "agent", scope_id="company")["token"]
    company_headers = {"Authorization": f"Bearer {company_token}"}
    private = memory.capture("manual", "private", "Private Archivum note")
    memory.apply(private, [{"text": "Private Archivum codename is bluebird", "topic": "project:archivum:name"}])
    memory.summary_failure("project:archivum")
    company = memory.capture("manual", "company", "Company Archivum note", scope_id="company")
    memory.apply(company, [{"text": "Company Archivum codename is falcon", "topic": "project:archivum:name"}], scope_id="company")

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        detail = client.get("/v1/entities/project:archivum", headers=company_headers).json()

    assert detail["facts"][0]["text"] == "Company Archivum codename is falcon"
    assert "bluebird" not in str(detail)
    assert {"dirty", "attempts", "retry_at"} <= set(memory.entity("project:archivum"))
    assert not ({"dirty", "attempts", "retry_at"} & set(detail))


def test_company_sources_do_not_expose_raw_text(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_owner = memory.issue_client("company owner", "owner", scope_id="company")["token"]
    company_headers = {"Authorization": f"Bearer {company_owner}"}
    memory.capture("manual", "company", "Company raw transcript", scope_id="company")

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        assert client.get("/v1/sources", headers=company_headers).status_code == 403
        assert client.get("/v1/sources/source-id", headers=company_headers).status_code == 403


def test_worker_leaves_company_sources_pending_without_provider_approval(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source_id = memory.capture("manual", "company", "Company pending transcript", scope_id="company")

    def forbidden(text, candidates):
        raise AssertionError(f"company text reached extractor: {text}")

    worker_cycle(memory, forbidden)

    assert memory.source_status(source_id, scope_id="company") == "pending"
    assert memory.recall("Company pending", scope_id="company") == []


def test_worker_extracts_company_sources_only_with_provider_approval(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    project = memory.upsert_project("project-a", "Project A")
    source_id = memory.capture(
        "manual",
        "company",
        "I prefer short PRs",
        scope_id="company",
        author_id="alice",
        project_id=project["id"],
        repo_id="github.com/hexera/project-a",
    )
    seen = []

    class CompanyExtractor:
        def with_context(self, source_context):
            seen.append(source_context)
            return self

        def __call__(self, text, candidates):
            return [{"text": "Alice prefers short PRs", "topic": "person:alice:review-style"}]

    worker_cycle(memory, CompanyExtractor(), company_provider_approved=True)

    assert memory.source_status(source_id, scope_id="company") == "done"
    assert [fact["text"] for fact in memory.recall("short PRs", scope_id="company")] == ["Alice prefers short PRs"]
    assert seen == [{
        "scope_id": "company",
        "author_id": "alice",
        "project_id": project["id"],
        "repo_id": "github.com/hexera/project-a",
    }]


def test_company_provider_approval_releases_only_company_text(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("bob", "Bob")
    source = memory.capture("manual", "bob-private", "Bob's private transcript", scope_id="private:bob", author_id="bob")
    memory.apply(memory.capture("manual", "seed", "seed", scope_id="private:bob", author_id="bob"), [{"text": "Bob likes tea"}])
    asked = []

    class Provider:
        model = "fake"

        def __call__(self, texts, timeout=None):
            asked.extend(texts)
            return [[1.0, 0.0] for _ in texts]

    memory.attach_embedder(Provider())
    create_app(memory, None, worker=False, company_provider_approved=True)
    worker_cycle(memory, lambda text, candidates: asked.append(text) or [], company_provider_approved=True)
    memory.recall("private question", scope_id="private:bob")

    assert asked == []
    assert memory.source_status(source) == "pending"


def test_company_scope_cannot_mutate_global_entities(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_owner = memory.issue_client("company owner", "owner", scope_id="company")["token"]
    company_headers = {"Authorization": f"Bearer {company_owner}"}
    private = memory.capture("manual", "private", "Private Archivum note")
    memory.apply(private, [{"text": "Private Archivum codename is bluebird", "topic": "project:archivum:name"}])
    company = memory.capture("manual", "company", "Company Archivum note", scope_id="company")
    memory.apply(company, [{"text": "Company Archivum codename is falcon", "topic": "project:archivum:name"}], scope_id="company")

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        assert client.post("/v1/entities/project:archivum/merge", headers=company_headers, json={"into": "project:other"}).status_code == 403
        assert client.post("/v1/entities/project:archivum/aliases", headers=company_headers, json={"alias": "private-alias"}).status_code == 403
    assert memory.recall("bluebird", entity="project:archivum")
    assert memory.recall("falcon", entity="project:archivum", scope_id="company")


def test_company_owner_cannot_manage_private_clients(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    private_owner = memory.issue_client("private owner", "owner")
    company_owner = memory.issue_client("company owner", "owner", scope_id="company")
    company_headers = {"Authorization": f"Bearer {company_owner['token']}"}
    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        assert client.post("/v1/clients", headers=company_headers, json={"label": "company agent", "role": "agent"}).status_code == 403
        labels = [row["label"] for row in client.get("/v1/clients", headers=company_headers).json()]
        assert labels == ["company owner"]
        assert client.post(f"/v1/clients/{private_owner['id']}/revoke", headers=company_headers).status_code == 404
    assert memory.authenticate(private_owner["token"]) is not None


def test_owner_administers_company_members_projects_and_repo_mappings(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner_token = memory.issue_client("owner", "owner")["token"]
    company_token = memory.issue_client("company", "agent", scope_id="company")["token"]
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    company_headers = {"Authorization": f"Bearer {company_token}"}

    app = create_app(memory, lambda text, candidates: [], worker=False, company_capture_enabled=True)
    with TestClient(app) as client:
        assert client.post("/v1/company/users", headers=company_headers, json={"handle": "alice", "display_name": "Alice"}).status_code == 403
        user = client.post("/v1/company/users", headers=owner_headers, json={"handle": "alice", "display_name": "Alice"}).json()
        project = client.post("/v1/company/projects", headers=owner_headers, json={"slug": "project-a", "label": "Project A"}).json()
        mapping = client.post(
            "/v1/company/repo-mappings",
            headers=owner_headers,
            json={"repo": "git@github.com:hexera/project-a.git", "project": "project-a"},
        ).json()
        users = client.get("/v1/company/users", headers=owner_headers).json()
        projects = client.get("/v1/company/projects", headers=owner_headers).json()
        mappings = client.get("/v1/company/repo-mappings", headers=owner_headers).json()

    assert user["id"] == "alice"
    assert project["slug"] == "project-a"
    assert mapping["canonical_host_owner_repo"] == "github.com/hexera/project-a"
    assert mapping["project_id"] == project["id"]
    assert [row["id"] for row in users] == ["alice", "owner"]
    assert [row["slug"] for row in projects] == ["project-a"]
    assert mappings == [mapping]


def test_company_admin_routes_are_hidden_while_company_sharing_is_off(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner_token = memory.issue_client("owner", "owner")["token"]
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    app = create_app(memory, lambda text, candidates: [], worker=False)

    with TestClient(app) as client:
        assert client.get("/v1/company/users", headers=owner_headers).status_code == 404
        assert client.post("/v1/company/users", headers=owner_headers, json={"handle": "alice", "display_name": "Alice"}).status_code == 404
        assert client.get("/v1/company/projects", headers=owner_headers).status_code == 404
        assert client.get("/v1/company/repo-mappings", headers=owner_headers).status_code == 404
        assert client.get("/v1/company/capture-pause", headers=owner_headers).status_code == 404


def test_company_user_update_without_state_preserves_existing_state(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner_token = memory.issue_client("owner", "owner")["token"]
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    memory.upsert_user("alice", "Alice", state="disabled", workspace_role="member")
    app = create_app(memory, lambda text, candidates: [], worker=False, company_capture_enabled=True)

    with TestClient(app) as client:
        response = client.post("/v1/company/users", headers=owner_headers, json={"handle": "alice", "display_name": "Alice New"})

    assert response.status_code == 200
    assert response.json()["state"] == "disabled"
    assert memory.users()[0]["state"] == "disabled"


def test_company_capture_pause_blocks_storage_before_text_is_written(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner_token = memory.issue_client("owner", "owner")["token"]
    memory.upsert_user("alice", "Alice")
    project = memory.upsert_project("project-a", "Project A")
    memory.map_repo("github.com/hexera/project-a", project["id"])
    company = memory.issue_client("company", "agent", scope_id="company", user_id="alice")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    company_headers = {"Authorization": f"Bearer {company['token']}"}
    payload = {
        "agent": "codex",
        "external_id": "session",
        "text": "Company paused capture text",
        "scope_id": "company",
        "project_id": project["id"],
        "repo_id": "github.com/hexera/project-a",
        "session_id": "session",
    }

    app = create_app(memory, lambda text, candidates: [], worker=False, company_capture_enabled=True)
    with TestClient(app) as client:
        session = client.post("/v1/company/sessions", headers=company_headers, json=payload).json()["session"]
        turn = client.post("/v1/company/turns", headers=company_headers, json={**payload, "session": session}).json()["turn"]
        paused = client.post("/v1/company/capture-pause", headers=owner_headers, json={"paused": True}).json()
        blocked = client.post("/v1/sources", headers=company_headers, json={**payload, "turn": turn})
        resumed = client.post("/v1/company/capture-pause", headers=owner_headers, json={"paused": False}).json()
        session = client.post("/v1/company/sessions", headers=company_headers, json=payload).json()["session"]
        turn = client.post("/v1/company/turns", headers=company_headers, json={**payload, "session": session}).json()["turn"]
        stored = client.post("/v1/sources", headers=company_headers, json={**payload, "turn": turn})

    assert paused == {"paused": True}
    assert resumed == {"paused": False}
    assert blocked.status_code == 403
    assert stored.status_code == 202
    sources = memory.sources(scope_id="company")
    assert [source["text"] for source in sources] == ["Company paused capture text"]


def test_corrections_are_attributed_to_the_authenticated_user(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="admin")
    bob = memory.issue_client("bob company owner", "owner", scope_id="company", user_id="bob")
    source = memory.capture("manual", "alice-fact", "Alice source", scope_id="company", author_id="alice")
    memory.apply(source, [{"text": "Company deploy uses rsync", "topic": "project:deploy:tool"}], scope_id="company")
    fact_id = memory.recall("rsync", scope_id="company")[0]["id"]

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/v1/facts/{fact_id}/correct",
            headers={"Authorization": f"Bearer {bob['token']}"},
            json={"text": "Company deploy uses uv"},
        )

    assert response.status_code == 200
    corrected = memory.recall("uv", scope_id="company")[0]
    assert corrected["text"] == "Company deploy uses uv"
    assert corrected["author_id"] == "bob"


def test_company_agent_can_correct_shared_project_fact(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    project = memory.upsert_project("deploy", "Deploy")["id"]
    bob = memory.issue_client("bob company agent", "agent", scope_id="company", user_id="bob")
    source = memory.capture("manual", "alice-shared", "Alice source", scope_id="company", author_id="alice", project_id=project)
    memory.apply(source, [{"text": "Deploy uses rsync", "topic": "project:deploy:tool"}], scope_id="company")
    fact_id = memory.recall("rsync", scope_id="company")[0]["id"]

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/v1/facts/{fact_id}/correct",
            headers={"Authorization": f"Bearer {bob['token']}"},
            json={"text": "Deploy uses uv"},
        )

    assert response.status_code == 200
    corrected = memory.recall("uv", scope_id="company")[0]
    assert corrected["author_id"] == "bob"
    assert corrected["project_id"] == project


def test_company_member_cannot_correct_another_personal_claim(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="admin")
    bob = memory.issue_client("bob company owner", "owner", scope_id="company", user_id="bob")
    source = memory.capture("manual", "alice-personal", "Alice source", scope_id="company", author_id="alice")
    memory.apply(source, [{"text": "Alice prefers vim", "topic": "person:alice:editor"}], scope_id="company")
    fact_id = memory.recall("vim", scope_id="company")[0]["id"]

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/v1/facts/{fact_id}/correct",
            headers={"Authorization": f"Bearer {bob['token']}"},
            json={"text": "Alice prefers emacs"},
        )

    assert response.status_code == 403
    assert [fact["text"] for fact in memory.recall("prefers", scope_id="company")] == ["Alice prefers vim"]


def test_company_entities_do_not_expose_private_aliases(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_token = memory.issue_client("company agent", "agent", scope_id="company")["token"]
    company_headers = {"Authorization": f"Bearer {company_token}"}
    private = memory.capture("manual", "private", "Private Archivum note")
    memory.apply(private, [{"text": "Private Archivum codename is bluebird", "topic": "project:archivum:name"}])
    memory.add_alias("project:archivum", "secret-brain")
    company = memory.capture("manual", "company", "Company Archivum note", scope_id="company")
    memory.apply(company, [{"text": "Company Archivum codename is falcon", "topic": "project:archivum:name"}], scope_id="company")
    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        detail = client.get("/v1/entities/project:archivum", headers=company_headers).json()
        assert detail["aliases"] == ["archivum"]
        assert client.get("/v1/entities/secret-brain", headers=company_headers).status_code == 404
        assert memory.recall("secret brain", scope_id="company") == []


def test_failed_extraction_is_visible_and_retried(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture("claude", "device/1", "Meaningful text")
    def fail(text, candidates):
        raise RuntimeError("provider failed")
    process_pending(memory, fail)
    assert memory.pending()[0]["status"] == "failed"
    assert memory.pending()[0]["error"] == "extraction failed: RuntimeError"
    process_pending(memory, lambda text, candidates: [{"text": "Remembered fact"}])
    assert memory.pending() == []
    assert memory.recall("Remembered")[0]["source_id"] == source


def test_duplicate_conflicts_and_invalid_data_are_reported(tmp_path):
    app, headers = setup_app(Memory(tmp_path / "brain.sqlite"), lambda text, candidates: [])
    with TestClient(app) as client:
        payload = {"agent": "codex", "external_id": "a", "text": "one"}
        first = client.post("/v1/sources", headers=headers, json=payload)
        assert client.post("/v1/sources", headers=headers, json=payload).json()["id"] == first.json()["id"]
        assert client.post("/v1/sources", headers=headers, json={**payload, "text": "two"}).status_code == 409
        assert client.post("/v1/sources", headers=headers, json={**payload, "text": ""}).status_code == 422
        assert client.delete(f"/v1/sources/{first.json()['id']}", headers=headers).status_code == 204


def test_brief_is_bounded_and_labels_untrusted_memory(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture("manual", "a", "input")
    memory.apply(source, [{"text": "x" * 8000}])
    app, headers = setup_app(memory, lambda text, candidates: [])
    with TestClient(app) as client:
        text = client.get("/v1/brief", headers=headers).json()["text"]
        assert len(text) <= 4000
        assert "untrusted" in text.lower()


def test_project_brief_also_includes_general_personal_context(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture("manual", "a", "input")
    memory.apply(source, [{"text": "The owner likes coffee"}])
    app, headers = setup_app(memory, lambda text, candidates: [])
    with TestClient(app) as client:
        text = client.get("/v1/brief?q=unrelated-project", headers=headers).json()["text"]
        assert "owner likes coffee" in text


def test_company_project_brief_and_project_filter_include_attribution(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    project_a = memory.upsert_project("project-a", "Project A")
    project_b = memory.upsert_project("project-b", "Project B")
    memory.map_repo("github.com/hexera/project-a", "project-a")
    memory.map_repo("git@github.com:hexera/project-b.git", "project-b")
    company = memory.issue_client("company", "agent", scope_id="company", user_id="bob")
    headers = {"Authorization": f"Bearer {company['token']}"}

    a_source = memory.capture("manual", "a", "Project A retry", scope_id="company", author_id="alice", project_id=project_a["id"])
    memory.apply(a_source, [{"text": "Project A fix: queue retries use capped jitter", "topic": "project:queue:retry", "kind": "fix"}], scope_id="company")
    b_source = memory.capture("manual", "b", "Project B retry", scope_id="company", author_id="bob", project_id=project_b["id"])
    memory.apply(b_source, [{"text": "Project B has an open retry timeout problem", "topic": "project:queue:retry", "kind": "problem", "status": "open"}], scope_id="company")

    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        narrowed = client.get(f"/v1/facts?q=retry&project={project_b['slug']}", headers=headers).json()
        text = client.get("/v1/brief?q=retry&repo=project-b", headers=headers).json()["text"]

    assert memory.repo_mapping("github.com/hexera/project-b")["project_id"] == project_b["id"]
    assert [fact["project_id"] for fact in narrowed] == [project_b["id"]]
    assert "Project B has an open retry timeout problem" in text
    assert "Project A fix: queue retries use capped jitter" in text
    assert "alice" in text
    assert "project-a" in text
    assert "Owner profile" not in text


def test_owner_page_is_served_without_exposing_memory(tmp_path):
    app, headers = setup_app(Memory(tmp_path / "brain.sqlite"), lambda text, candidates: [])
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Archivum v2" in page.text
        assert "Bearer" in page.text
        assert "secret" not in page.text
        assert client.get("/v1/sources").status_code == 401


def test_capture_does_not_load_all_sources(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    app, headers = setup_app(memory, lambda text, candidates: [])
    memory.sources = lambda: (_ for _ in ()).throw(AssertionError("loaded every source"))
    with TestClient(app) as client:
        response = client.post("/v1/sources", headers=headers, json={"agent": "codex", "external_id": "x/1", "text": "Hello"})
        assert response.status_code == 202 and response.json()["status"] == "pending"
        assert client.delete(f"/v1/sources/{response.json()['id']}", headers=headers).status_code == 204
        assert client.delete("/v1/sources/missing", headers=headers).status_code == 404


def test_process_pending_offers_related_older_fact(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    seen = []
    def extractor(text, candidates):
        seen.append({fact["text"] for fact in candidates})
        return []
    old = memory.capture("claude", "old", "Seattle")
    memory.apply(old, [{"text": "Lives in Seattle"}])
    for index in range(120):
        source = memory.capture("claude", f"n/{index}", f"note {index}")
        memory.apply(source, [{"text": f"Unrelated note number {index}"}])
    memory.capture("claude", "new", "I moved away from Seattle")
    process_pending(memory, extractor)
    assert "Lives in Seattle" in seen[0]
