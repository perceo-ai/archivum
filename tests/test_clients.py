from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory


def test_owner_and_agent_credentials_are_independent_and_revocable(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner = memory.issue_client("owner", "owner")
    agent = memory.issue_client("codex laptop", "agent")
    headers = lambda token: {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        assert client.get("/v1/brief", headers=headers(agent["token"])).status_code == 200
        assert client.get("/v1/sources", headers=headers(agent["token"])).status_code == 403
        assert client.get("/v1/history", headers=headers(agent["token"])).status_code == 403
        assert client.delete("/v1/sources/anything", headers=headers(agent["token"])).status_code == 403
        assert client.post("/v1/facts/anything/correct", headers=headers(agent["token"]), json={"text": "no"}).status_code == 403
        assert client.post("/v1/clients", headers=headers(agent["token"]), json={"label": "bad", "role": "owner"}).status_code == 403
        created = client.post("/v1/clients", headers=headers(owner["token"]), json={"label": "instinct", "role": "agent"})
        assert created.status_code == 201
        new_agent = created.json()
        listed = client.get("/v1/clients", headers=headers(owner["token"])).json()
        assert all("token" not in item for item in listed)
        assert agent["token"].encode() not in (tmp_path / "brain.sqlite").read_bytes()
        assert client.post(f"/v1/clients/{agent['id']}/revoke", headers=headers(owner["token"])).status_code == 204
        assert client.get("/v1/brief", headers=headers(agent["token"])).status_code == 401
        assert client.get("/v1/brief", headers=headers(new_agent["token"])).status_code == 200
        assert client.get("/v1/clients", headers=headers(owner["token"])).status_code == 200


def test_generic_ingestion_is_client_scoped_and_idempotent(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    first = memory.issue_client("first", "agent")
    second = memory.issue_client("second", "agent")
    payload = {"source": "instinct", "event_id": "event-1", "text": "I enjoy coffee"}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        first_headers = {"Authorization": f"Bearer {first['token']}"}
        second_headers = {"Authorization": f"Bearer {second['token']}"}
        response = client.post("/v1/ingest", headers=first_headers, json=payload)
        assert response.status_code == 202
        assert response.json()["status"] == "pending"
        assert client.post("/v1/ingest", headers=first_headers, json=payload).json()["id"] == response.json()["id"]
        assert client.post("/v1/ingest", headers=first_headers, json={**payload, "text": "different"}).status_code == 409
        assert client.post("/v1/ingest", headers=second_headers, json=payload).json()["id"] != response.json()["id"]
        long_payload = {"source": "s" * 90, "event_id": "e" * 500, "text": "long identifier"}
        assert client.post("/v1/ingest", headers=first_headers, json=long_payload).status_code == 202
        hook = {"agent": "codex", "external_id": "session-1", "text": "first"}
        first_hook = client.post("/v1/sources", headers=first_headers, json=hook)
        second_hook = client.post("/v1/sources", headers=second_headers, json={**hook, "text": "second"})
        assert first_hook.status_code == second_hook.status_code == 202
        assert first_hook.json()["id"] != second_hook.json()["id"]


def test_bootstrap_refuses_to_replace_an_active_owner(tmp_path):
    import pytest

    memory = Memory(tmp_path / "brain.sqlite")
    owner = memory.issue_client("owner", "owner", bootstrap=True)
    with pytest.raises(ValueError, match="active owner"):
        memory.issue_client("owner", "owner", bootstrap=True)
    assert memory.revoke_client(owner["id"])
    assert memory.issue_client("recovery", "owner", bootstrap=True)["token"]
