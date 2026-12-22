from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.entities import entity_key
from archivum_v2.memory import Memory


def store(memory, name, *items):
    source = memory.capture("test", name, "synthetic")
    memory.apply(source, [dict(item) for item in items])
    return {fact["text"]: fact["id"] for fact in memory.recall(limit=100)}


def dirty(memory):
    with memory.connect() as database:
        return {row[0] for row in database.execute("SELECT key FROM entities WHERE dirty = 1")}


def clean(memory):
    with memory.connect() as database:
        database.execute("UPDATE entities SET dirty = 0")


def test_entity_key():
    assert entity_key("owner:home-city") == "owner"
    assert entity_key("project:archivum:deploy") == "project:archivum"
    assert entity_key("project:archivum") is None
    assert entity_key(None) is None


def test_entities_are_derived_and_marked_dirty(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    ids = store(memory, "a",
                {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"},
                {"text": "Archivum stores SQLite", "topic": "project:archivum:storage"},
                {"text": "The owner likes tea", "topic": "owner:drink"},
                {"text": "No topic here"})
    listed = {entity["key"]: entity for entity in memory.entities()}
    assert set(listed) == {"project:archivum", "owner"}
    assert listed["project:archivum"]["fact_count"] == 2
    assert listed["project:archivum"]["kind"] == "project" and listed["project:archivum"]["name"] == "archivum"
    assert dirty(memory) == {"project:archivum", "owner"}
    clean(memory)
    memory.correct(ids["The owner likes tea"], "The owner likes coffee")
    assert dirty(memory) == {"owner"}
    clean(memory)
    later = memory.capture("test", "later", "x")
    memory.apply(later, [{"text": "Archivum deploys nightly", "topic": "project:archivum:schedule"}])
    memory.delete_source(later)
    assert dirty(memory) == {"project:archivum"}
    detail = memory.entity("project:archivum")
    assert sorted(fact["text"] for fact in detail["facts"]) == ["Archivum deploys with rsync", "Archivum stores SQLite"]
    assert memory.entity("project:nothing") is None


def test_merge_rewrites_all_facts_and_redirects_new_ones(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    ids = store(memory, "a",
                {"text": "CRS v4 used OCC 7.7", "topic": "project:hexera-crs-v4:kernel", "occurred_at": "2026-10-01"},
                {"text": "CRS deploys to GKE", "topic": "project:hexera-crs:deploy", "occurred_at": "2026-10-01"})
    old = ids["CRS v4 used OCC 7.7"]
    newer = memory.capture("test", "b", "x")
    memory.apply(newer, [{"text": "CRS v4 uses OCC 7.8", "topic": "project:hexera-crs-v4:kernel", "occurred_at": "2026-11-01", "supersedes": old}])
    memory.merge_entity("project:hexera-crs-v4", "project:hexera-crs")
    with memory.connect() as database:
        topics = {row[0] for row in database.execute("SELECT topic FROM facts")}
    assert topics == {"project:hexera-crs:kernel", "project:hexera-crs:deploy"}
    assert "project:hexera-crs-v4" not in {entity["key"] for entity in memory.entities()}
    current = {fact["text"]: fact["id"] for fact in memory.recall(limit=100)}
    later = memory.capture("test", "c", "x")
    memory.apply(later, [{"text": "CRS uses OCC 7.9", "topic": "project:hexera-crs-v4:kernel", "occurred_at": "2026-12-01",
                          "supersedes": current["CRS v4 uses OCC 7.8"]}])
    texts = {fact["text"] for fact in memory.recall(limit=100)}
    assert texts == {"CRS deploys to GKE", "CRS uses OCC 7.9"}
    assert memory.recall("OCC", entity="project:hexera-crs")[0]["topic"] == "project:hexera-crs:kernel"
    assert memory.resolve_entity("hexera-crs-v4") == "project:hexera-crs"
    assert memory.resolve_entity("project:hexera-crs-v4") == "project:hexera-crs"


def test_alias_resolves_repo_names(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Conductor ships a desktop app", "topic": "project:conductor-arch:desktop"},
          {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"})
    assert memory.resolve_entity("Archivum") == "project:archivum"
    assert memory.resolve_entity("perceo-ai/archivum") == "project:archivum"
    assert memory.resolve_entity("archductor") is None
    memory.add_alias("project:conductor-arch", "Archductor")
    assert memory.resolve_entity("archductor") == "project:conductor-arch"
    assert "archductor" in memory.entity("project:conductor-arch")["aliases"]
    assert memory.recall("desktop", entity="archductor")[0]["text"] == "Conductor ships a desktop app"


def test_existing_databases_get_entities_backfilled(tmp_path):
    path = tmp_path / "brain.sqlite"
    memory = Memory(path)
    store(memory, "a", {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"})
    with memory.connect() as database:
        database.execute("DROP TABLE entities")
    reopened = Memory(path)
    assert [entity["key"] for entity in reopened.entities()] == ["project:archivum"]
    assert dirty(reopened) == {"project:archivum"}


def test_entity_routes_need_agent_access_and_merge_needs_owner(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"},
          {"text": "Old name fact", "topic": "project:archivum-v2:deploy-host"})
    owner = {"Authorization": f"Bearer {memory.issue_client('owner', 'owner')['token']}"}
    agent = {"Authorization": f"Bearer {memory.issue_client('agent', 'agent')['token']}"}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        assert client.get("/v1/entities").status_code == 401
        listed = client.get("/v1/entities", headers=agent).json()
        assert {entity["key"] for entity in listed} == {"project:archivum", "project:archivum-v2"}
        detail = client.get("/v1/entities/project:archivum", headers=agent).json()
        assert detail["facts"][0]["text"] == "Archivum deploys with rsync"
        assert client.get("/v1/entities/project:nothing", headers=agent).status_code == 404
        assert client.post("/v1/entities/project:archivum-v2/merge", headers=agent, json={"into": "project:archivum"}).status_code == 403
        assert client.post("/v1/entities/project:archivum/aliases", headers=agent, json={"alias": "brain"}).status_code == 403
        assert client.post("/v1/entities/project:archivum-v2/merge", headers=owner, json={"into": "project:archivum"}).status_code == 200
        assert client.post("/v1/entities/project:archivum/merge", headers=owner, json={"into": "project:archivum"}).status_code == 422
        assert client.post("/v1/entities/project:archivum/aliases", headers=owner, json={"alias": "brain"}).status_code == 200
        assert {entity["key"] for entity in client.get("/v1/entities", headers=agent).json()} == {"project:archivum"}
        assert len(client.get("/v1/entities/project:archivum-v2", headers=agent).json()["facts"]) == 2  # follows the redirect
