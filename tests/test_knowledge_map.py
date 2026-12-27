import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import synthetic
from archivum_v2 import knowledge_map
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

    def links(self, **params):
        return {(link["a"], link["b"]): (link["sources"], link["named"]) for link in self.get("/v1/map", **params)["links"]}

    def age(self, text, days):
        """Pretend the fact with this text was learned that many days ago."""
        when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.memory.connect() as database:
            assert database.execute("UPDATE facts SET recorded_at = ? WHERE text = ?", (when, text)).rowcount == 1


@pytest.fixture
def brain(tmp_path):
    return Brain(tmp_path)


def test_things_carry_their_size_and_recency(brain):
    brain.learn(("project:lighthouse:status", "It is live"), ("project:lighthouse:design", "It is blue"), ("person:ada:role", "She reviews"))
    brain.age("It is blue", 60)
    for days, recent in ((None, 2), (7, 1), (30, 1), (90, 2)):
        nodes = {node["key"]: node for node in brain.get("/v1/map", **({"days": days} if days else {}))["nodes"]}
        assert set(nodes) == {"project:lighthouse", "person:ada"}
        assert nodes["project:lighthouse"] == {**nodes["project:lighthouse"], "kind": "project", "name": "lighthouse", "facts": 2, "links": 1, "recent": recent}
    brain.get("/v1/map", days=8, status=422)


def test_links_come_only_from_shared_sources_and_names_in_facts(brain):
    brain.learn(("project:lighthouse:status", "It is live"), ("tool:sqlite:usage", "It stores rows"))
    brain.learn(("project:orchard:storage", "Orchard also keeps rows in SQLite"))
    brain.learn(("person:ada:role", "She reviews"))
    assert brain.links() == {("project:lighthouse", "tool:sqlite"): (1, 0), ("project:orchard", "tool:sqlite"): (0, 1)}


ORDINARY = {
    "person:will": "the deploy will run at noon", "person:mark": "Tests mark the row as done", "person:may": "it may fail on Mondays",
    "person:grace": "There is a grace period of 7 days", "tool:rust": "old pipes rust in the cellar", "tool:just": "It just works",
    "tool:cursor": "the database cursor is closed late", "tool:notion": "Drop the notion of tenants", "tool:linear": "Growth is linear",
    "tool:slack": "leave some slack in the schedule", "tool:signal": "Send a stop signal first", "tool:things": "Two things are left",
    "tool:less": "it uses less memory", "tool:fly": "Bugs are fixed on the fly", "project:compass": "A compass icon was added",
    "machine:core": "the core idea is simple", "service:render": "Pages render slowly", "tool:word": "Every word is counted",
    "project:history": "git history was rewritten", "tool:node": "A tree node has two children", "tool:make": "They make bread",
    "tool:swift": "a swift reply is best", "org:apple": "An apple icon", "project:brain": "Use your brain", "tool:bolt": "Tighten the bolt",
    "project:open-source": "the licence is open source", "project:next-step": "The next-step is review", "machine:spare-laptop": "a spare laptop helps",
    "service:login": "The login page is blue", "tool:sentry": "Will met a Sentry and Mark at the gate",
    "project:backend": "the backend is slow", "project:frontend": "The frontend is blue", "service:webhook": "a webhook arrives twice", "project:roadmap": "the roadmap is long",
    "project:changelog": "write a changelog", "service:cron": "a cron job runs nightly", "tool:json": "it answers in JSON", "tool:regex": "one regex is wrong",
    "tool:docker": "it runs in docker", "person:jordan": "a trip to Jordan", "person:paris": "the office in paris", "person:april": "it ships in April",
    "project:docker-backend": "the docker backend is slow", "org:meta": "the page has a meta description", "person:christian": "a Christian holiday",
}


@pytest.mark.parametrize("key", ORDINARY)
def test_ordinary_words_in_a_sentence_are_not_a_link(brain, key):
    brain.learn((f"{key}:status", "x"))
    brain.learn(("project:zeta:status", ORDINARY[key]))
    assert brain.links() == {}


def test_a_thing_named_like_a_word_still_links_through_a_session_or_the_facts_topic(brain):
    brain.learn(("tool:slack:usage", "x"), ("person:ada:role", "She reviews"))
    brain.learn(("project:zeta:tool:slack", "Alerts go to the release channel"))
    brain.learn(("project:orchard:slack", "There is a week of slack"))
    assert brain.links() == {("person:ada", "tool:slack"): (1, 0), ("project:zeta", "tool:slack"): (0, 1)}


def test_the_longest_name_wins(brain):
    for key in ("org:zerbo", "machine:zerbo-control", "project:quix"):
        brain.learn((f"{key}:status", f"about {key.split(':')[0]}"))  # the same text twice would be one fact
    brain.learn(("person:ada:task", "ada restarts zerbo-control"))
    brain.learn(("person:bo:task", "bo restarts zerbo control for zerbo"))
    brain.learn(("person:cy:task", "cy tried quix-legacy, old_quix and quix.example.com"))  # other things, not this one
    assert brain.links() == {("machine:zerbo-control", "person:ada"): (0, 1), ("machine:zerbo-control", "person:bo"): (0, 1), ("org:zerbo", "person:bo"): (0, 1)}


def test_things_are_not_linked_for_sharing_a_name(brain):
    brain.learn(("service:quix:status", "x"))
    brain.learn(("project:quix:status", "Quix stores rows"))
    assert brain.links() == {}
    brain.learn(("service:quix:port", "y"), ("project:quix:port", "z"))  # a session about both is evidence
    assert brain.links() == {("project:quix", "service:quix"): (1, 0)}


def test_a_name_that_two_things_share_links_to_neither(brain):
    brain.learn(("service:quix:status", "about the service"))
    brain.learn(("project:quix:status", "about the project"))
    brain.learn(("org:zerbo:status", "about zerbos"), )
    brain.learn(("tool:zerbo-quix:status", "about the tool"))
    brain.learn(("machine:zerbo-quix:status", "about the machine"))
    brain.learn(("person:ada:taste", "ada likes quix"))
    brain.learn(("person:bo:taste", "bo likes zerbo-quix"))  # nor to the shorter names inside it
    assert brain.links() == {}
    brain.learn(("person:cy:service:quix", "cy keeps it running"))  # the kind says which one is meant
    assert brain.links() == {("person:cy", "service:quix"): (0, 1)}


def test_a_mention_counts_for_much_less_than_a_shared_session(brain):
    brain.learn(("project:quix:status", "x"), ("person:ada:role", "She reviews"))
    brain.learn(("person:bo:role", "bo likes quix"))
    strength = {link["b"]: link["strength"] for link in brain.get("/v1/map")["links"] if link["a"].startswith("person")}
    links = {(link["a"], link["b"]): link["strength"] for link in brain.get("/v1/map")["links"]}
    assert strength and links["person:bo", "project:quix"] <= links["person:ada", "project:quix"] / 3


def test_a_period_shows_only_links_with_evidence_from_it(brain):
    brain.learn(("project:quix:status", "quix old"), ("person:ada:role", "ada old"))
    brain.learn(("person:bo:role", "bo likes quix"))
    brain.learn(("project:quix:color", "quix new"), ("person:cy:role", "cy new"))
    brain.learn(("person:ada:hobby", "ada new"))  # new, but it says nothing about the link
    for text in ("quix old", "ada old", "bo likes quix"):
        brain.age(text, 20)
    assert brain.links(days=7) == {("person:cy", "project:quix"): (1, 0)}
    assert len(brain.links(days=30)) == len(brain.links()) == 3
    assert brain.get("/v1/map/link", a="person:ada", b="project:quix", days=7) == {"sources": [], "source_count": 0, "facts": [], "fact_count": 0}
    assert brain.get("/v1/map/link", a="person:ada", b="project:quix", days=30)["source_count"] == 1


def test_a_period_lists_shared_topics_by_what_was_learned_in_it(brain):
    brain.learn(("project:quix:deployment", "quix old"))
    brain.learn(("person:ada:deployment", "ada new"))
    brain.age("quix old", 20)
    assert brain.get("/v1/map", days=7)["topics"] == [{"name": "deployment", "things": {"person:ada": 1}}]


def test_the_map_is_worked_out_once_until_the_facts_change(brain, monkeypatch):
    built = []
    build = knowledge_map.KnowledgeMap._build
    monkeypatch.setattr(knowledge_map.KnowledgeMap, "_build", lambda self, *arguments: built.append(1) or build(self, *arguments))

    def changed():
        """Whether the next visits work anything out again, and never more than once."""
        built.clear()
        for _ in range(3):
            brain.get("/v1/map")
        assert len(built) <= 1
        return bool(built)

    first = brain.learn(("project:quix:status", "x"), ("person:ada:role", "She reviews"))
    assert changed() and not changed()
    brain.memory.capture("claude", "waiting", "not read yet")  # a session waiting to be read changes no fact
    brain.memory.store_summary("project:quix", "A summary.", [])
    assert not changed()
    brain.memory.correct(brain.memory.recall("reviews")[0]["id"], "ada likes quix")
    assert changed() and brain.links() == {("person:ada", "project:quix"): (0, 1)}
    second = brain.learn(("tool:zed:status", "y"))
    assert changed()
    brain.memory.delete_source(second)
    assert changed()
    brain.memory.add_alias("project:quix", "quixotica")
    assert changed()
    brain.learn(("person:bo:role", "bo"))
    changed()
    brain.memory.merge_entity("person:bo", "person:ada")
    assert changed()
    brain.memory.delete_source(first)
    assert changed()
    Memory(brain.path).capture("claude", "other", "x")
    Memory(brain.path).correct(brain.memory.recall("quix")[0]["id"], "nothing to see")  # changed by another program
    assert changed()


def test_a_period_moves_on_although_no_fact_changed(brain, monkeypatch):
    brain.learn(("project:quix:status", "x"))
    assert brain.get("/v1/map", days=7)["nodes"][0]["recent"] == 1
    later = time.time() + 8 * 86400
    monkeypatch.setattr(knowledge_map.time, "time", lambda: later)
    assert brain.get("/v1/map", days=7)["nodes"][0]["recent"] == 0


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
    assert brain.get("/v1/map/link", a="tool:sqlite", b="person:nobody") == {"sources": [], "source_count": 0, "facts": [], "fact_count": 0}


def test_a_link_with_much_evidence_says_how_much_there_is(brain):
    for number in range(35):
        brain.learn((f"project:quix:k{number}", f"P {number}"), (f"tool:zed:k{number}", f"zed serves quix {number}"))
    why = brain.get("/v1/map/link", a="tool:zed", b="project:quix")
    assert (len(why["sources"]), why["source_count"], len(why["facts"]), why["fact_count"]) == (30, 35, 30, 35)
    assert brain.links() == {("project:quix", "tool:zed"): (35, 35)}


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
    started = time.perf_counter()
    for _ in range(10):
        assert brain.client.get("/v1/map", headers=brain.owner).content == response.content
    assert (time.perf_counter() - started) / 10 < took / 2
    assert brain.path.read_bytes() == before
