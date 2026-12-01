from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending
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
