import time

import pytest
from fastapi.testclient import TestClient

import synthetic
from archivum_v2.api import create_app
from archivum_v2.knowledge_map import NEAREST
from archivum_v2.memory import Memory


class Brain:
    def __init__(self, tmp_path):
        self.path = tmp_path / "brain.sqlite"
        self.memory = Memory(self.path)
        self.owner = {"Authorization": f"Bearer {self.memory.issue_client('owner', 'owner')['token']}"}
        self.client = TestClient(create_app(self.memory, lambda text, candidates: [], worker=False))
        self.count = 0

    def learn(self, *facts, scope_id="private:owner"):
        """One source with these (topic, text) facts; returns its id."""
        self.count += 1
        source = self.memory.capture("claude", f"s{self.count}", f"session {self.count}", scope_id=scope_id)
        self.memory.apply(source, [{"topic": topic, "text": text} for topic, text in facts], scope_id=scope_id)
        return source

    def get(self, path, status=200, **params):
        response = self.client.get(path, params=params, headers=self.owner)
        assert response.status_code == status, response.text
        return response.json() if status == 200 else None

    def links(self):
        return {(link["a"], link["b"]): (link["sources"], link["named"]) for link in self.get("/v1/map")["links"]}


@pytest.fixture
def brain(tmp_path):
    return Brain(tmp_path)


def test_things_carry_their_size_and_recency(brain):
    brain.learn(("project:lighthouse:status", "It is live"), ("project:lighthouse:design", "It is blue"), ("person:ada:role", "She reviews"))
    with brain.memory.connect() as database:
        database.execute("UPDATE facts SET recorded_at = '2020-01-01T00:00:00+00:00' WHERE text = 'It is blue'")
    nodes = {node["key"]: node for node in brain.get("/v1/map")["nodes"]}
    assert set(nodes) == {"project:lighthouse", "person:ada"}
    assert nodes["project:lighthouse"] == {**nodes["project:lighthouse"], "kind": "project", "name": "lighthouse", "facts": 2, "links": 1,
                                           "recent": {"7": 1, "30": 1, "90": 1}}


def test_links_come_only_from_shared_sources_and_names_in_facts(brain):
    brain.learn(("project:lighthouse:status", "It is live"), ("tool:sqlite:usage", "It stores rows"))
    brain.learn(("project:orchard:storage", "Orchard also keeps rows in SQLite"))
    brain.learn(("person:ada:role", "She reviews"))
    assert brain.links() == {("project:lighthouse", "tool:sqlite"): (1, 0), ("project:orchard", "tool:sqlite"): (0, 1)}


def test_names_match_whole_words_and_never_everyday_ones(brain):
    brain.learn(("tool:rust:usage", "x"))
    brain.learn(("tool:make:usage", "y"))
    brain.learn(("project:night-train:status", "z"))
    brain.learn(("person:ada:role", "Trust her to make plans for the night train"))
    assert brain.links() == {("person:ada", "project:night-train"): (0, 1)}


def test_replaced_facts_make_no_links(brain):
    brain.learn(("tool:sqlite:usage", "x"))
    brain.learn(("project:orchard:storage", "Orchard uses sqlite"))
    fact = brain.memory.recall("orchard")[0]
    assert brain.links()
    brain.memory.correct(fact["id"], "Orchard uses flat files")
    assert brain.links() == {}


def test_topics_are_listed_only_when_things_share_them(brain):
    brain.learn(("project:lighthouse:deployment", "a"), ("project:lighthouse:deployment", "b"), ("project:lighthouse:color", "c"))
    brain.learn(("project:orchard:deployment", "d"))
    assert brain.get("/v1/map")["topics"] == [{"name": "deployment", "things": {"project:lighthouse": 2, "project:orchard": 1}}]
    assert sorted(fact["text"] for fact in brain.get("/v1/map/topic", name="deployment")) == ["a", "b", "d"]


def test_a_link_shows_its_evidence(brain):
    shared = brain.learn(("project:lighthouse:status", "It is live"), ("tool:sqlite:usage", "It stores rows"))
    brain.learn(("project:lighthouse:storage", "Lighthouse keeps rows in sqlite"))
    why = brain.get("/v1/map/link", a="tool:sqlite", b="project:lighthouse")
    assert [(source["id"], source["agent"]) for source in why["sources"]] == [(shared, "claude")]
    assert "text" not in why["sources"][0]
    assert [fact["text"] for fact in why["facts"]] == ["Lighthouse keeps rows in sqlite"]
    assert brain.get("/v1/map/link", a="tool:sqlite", b="person:nobody") == {"sources": [], "facts": []}


def test_a_fact_shows_every_version_with_its_sources(brain):
    first = brain.learn(("owner:editor", "The owner uses vim"))
    old = brain.memory.recall("vim")[0]["id"]
    middle = brain.memory.correct(old, "The owner uses emacs")
    last = brain.memory.correct(middle, "The owner uses helix")
    for asked in (old, middle, last):
        versions = brain.get(f"/v1/facts/{asked}/versions")
        assert [version["text"] for version in versions] == ["The owner uses helix", "The owner uses emacs", "The owner uses vim"]
        assert [version["current"] for version in versions] == [True, False, False]
    assert versions[-1]["sources"][0]["id"] == first and versions[0]["sources"][0]["agent"] == "owner"
    brain.get("/v1/facts/missing/versions", status=404)


def test_only_the_private_owner_sees_the_map_and_only_private_facts(brain):
    brain.learn(("project:secret-company:status", "x"), ("project:lighthouse:status", "company side"), scope_id="company")
    brain.learn(("project:lighthouse:status", "private side"))
    company_fact = brain.memory.recall("company side", scope_id="company")[0]["id"]
    assert [node["key"] for node in brain.get("/v1/map")["nodes"]] == ["project:lighthouse"]
    assert brain.links() == {}
    assert [fact["text"] for fact in brain.get("/v1/map/topic", name="status")] == ["private side"]
    brain.get(f"/v1/facts/{company_fact}/versions", status=404)
    agent = brain.memory.issue_client("agent", "agent")["token"]
    company = brain.memory.issue_client("company", "owner", scope_id="company")["token"]
    for token in (agent, company):
        for path in ("/v1/map", "/v1/map/topic?name=status", "/v1/map/link?a=x&b=y", f"/v1/facts/{company_fact}/versions"):
            assert brain.client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 403
    assert brain.client.get("/v1/map").status_code == 401


def test_a_full_memory_is_quick_small_and_untouched(brain):
    synthetic.fill(brain.memory)
    before = brain.path.read_bytes()
    started = time.perf_counter()
    response = brain.client.get("/v1/map", headers=brain.owner)
    took = time.perf_counter() - started
    found = response.json()
    assert sum(node["facts"] for node in found["nodes"]) == 4250
    # Every link is among the strongest of one of its ends, and each thing still says how many it has in all.
    order = {}
    for link in found["links"]:
        for end in (link["a"], link["b"]):
            order[end] = order.get(end, 0) + 1
    assert all(node["links"] >= min(order.get(node["key"], 0), NEAREST) for node in found["nodes"])
    assert len(found["links"]) <= NEAREST * len(found["nodes"])
    assert took < 3 and len(response.content) < 600_000
    assert brain.path.read_bytes() == before
