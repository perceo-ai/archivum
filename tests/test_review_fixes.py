"""Regression tests for findings of the memory-upgrade review."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

from archivum_v2 import oauth
from archivum_v2.api import embed_pending, summarize_dirty, worker_cycle
from archivum_v2.memory import Memory
from archivum_v2.search import VectorIndex
from archivum_v2.topics import normalize_topic


def store(memory, name, *items):
    source = memory.capture("test", name, "synthetic")
    memory.apply(source, [dict(item) for item in items])


class Summaries:
    def __init__(self):
        self.calls = []

    def __call__(self, entity, facts):
        self.calls.append((entity["key"], sorted(fact["text"] for fact in facts)))
        return {"summary": "s", "fact_ids": [fact["id"] for fact in facts]}


def test_slash_in_a_name_is_normalized():
    assert normalize_topic("project:perceo-ai/archivum:deploy") == "project:perceo-ai-archivum:deploy"


def test_unresolvable_entity_keys_neither_crash_nor_borrow_facts(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"})
    with memory.connect() as database:  # topics stored before normalization existed
        source = database.execute("SELECT id FROM sources").fetchone()[0]
        database.execute("INSERT INTO facts(id, text, recorded_at, source_id, topic) VALUES ('legacy1', 'Legacy fact', '2026-01-01', ?, 'Project:Legacy:x')", (source,))
        database.execute("INSERT INTO facts(id, text, recorded_at, source_id, topic) VALUES ('slash1', 'Slash fact', '2026-01-01', ?, 'project:perceo-ai/archivum:x')", (source,))
        database.execute(
            "INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES ('private:owner', 'legacy1', ?), ('private:owner', 'slash1', ?)",
            (source, source),
        )
    memory = Memory(tmp_path / "brain.sqlite")
    with memory.connect() as database:
        database.execute("INSERT OR IGNORE INTO entities(key, kind, name) VALUES ('project:perceo-ai/archivum', 'project', 'perceo-ai/archivum')")
        database.execute("UPDATE entities SET dirty = 1")
    summaries = Summaries()
    for _ in range(3):
        summarize_dirty(memory, summaries)
    by_key = dict(summaries.calls)
    assert by_key["project:archivum"] == ["Archivum deploys with rsync"]
    assert all("Archivum deploys with rsync" not in texts for key, texts in summaries.calls if key != "project:archivum")


def test_worker_cycle_never_raises(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")

    def broken(limit):
        raise RuntimeError("database is locked")

    memory.claim_dirty_entities = broken
    worker_cycle(memory, lambda text, candidates: [], Summaries())  # must not raise


def test_worker_embeds_a_bounded_number_of_batches_per_cycle(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", *[{"text": f"fact number {n}", "topic": f"project:p:f{n}"} for n in range(100)])

    def embedder(texts, timeout=None):
        return [[1.0, 0.0] for _ in texts]

    embedder.model = "fake"
    memory.attach_embedder(embedder)
    embed_pending(memory, embedder, batch=32, max_batches=2)
    assert len(memory.facts_without_vectors("fake", 1000)) == 36
    embed_pending(memory, embedder, batch=32)
    assert memory.facts_without_vectors("fake", 1000) == []


def test_remote_tools_run_off_the_event_loop(tmp_path, monkeypatch):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "The owner drinks espresso", "topic": "owner:drink"})
    client = memory.issue_client("oauth: test", "agent")

    def slow(texts, timeout=None):
        time.sleep(0.5)
        raise TimeoutError("slow endpoint")

    slow.model = "fake"
    memory.attach_embedder(slow)
    monkeypatch.setattr(oauth, "get_access_token", lambda: SimpleNamespace(subject=client["id"]))
    server, _ = oauth.create_remote_mcp(memory, "http://localhost", lambda q, repo="", scope_id="private:owner": "brief")

    async def both():
        started = time.monotonic()
        results = await asyncio.gather(server.call_tool("recall", {"query": "espresso"}),
                                       server.call_tool("recall", {"query": "espresso"}))
        return time.monotonic() - started, results

    elapsed, results = asyncio.run(both())
    assert elapsed < 0.9  # two 0.5 s embeddings ran concurrently, not one after the other on the loop
    assert json.loads(results[0][0].text)["mode"] == "keyword"


def test_vector_index_never_mixes_ids_and_matrix(tmp_path):
    sizes = {0: 3, 1: 7}

    class Source:
        version = 0

        def vector_state(self):
            return (self.version, None, None, "m")

        def vectors_for(self, model):
            count = sizes[self.version % 2]
            return [(f"v{self.version % 2}-{n}", bytes(4 * 4)) for n in range(count)]

    source, index, errors, stop = Source(), VectorIndex(), [], threading.Event()

    def reload():
        while not stop.is_set():
            source.version += 1
            index.load(source)

    def search():
        while not stop.is_set():
            try:
                index.search([1.0, 0.0, 0.0, 0.0])
                snapshot = index.state[1]
                assert len(snapshot.ids) == (snapshot.matrix.shape[0] if snapshot.matrix.size else 0)
            except Exception as error:  # noqa: BLE001
                errors.append(repr(error))

    threads = [threading.Thread(target=reload), threading.Thread(target=search), threading.Thread(target=search)]
    for thread in threads:
        thread.start()
    time.sleep(0.5)
    stop.set()
    for thread in threads:
        thread.join()
    assert errors == []
