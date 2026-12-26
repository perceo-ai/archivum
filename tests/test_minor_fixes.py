"""Regression tests for the minor findings deferred from the memory-upgrade review."""
import io
import json
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from archivum_v2 import hooks
from archivum_v2.api import brief_text, create_app, embed_pending
from archivum_v2.entities import Summarizer, normalize_name
from archivum_v2.memory import Memory
from archivum_v2.search import Embedder


def store(memory, name, *items):
    source = memory.capture("test", name, "synthetic")
    memory.apply(source, [dict(item) for item in items])
    return {fact["text"]: fact["id"] for fact in memory.recall(limit=100)}


def test_vectors_are_not_stored_for_facts_that_changed_while_embedding(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "CRS v4 kernel is OCC", "topic": "project:crs-v4:kernel"},
          {"text": "CRS deploys to GKE", "topic": "project:crs:deploy"})

    def embedder(texts, timeout=None):
        memory.merge_entity("project:crs-v4", "project:crs")  # lands mid-batch
        return [[1.0, 0.0] for _ in texts]

    embedder.model = "fake"
    embed_pending(memory, embedder, max_batches=1)
    stale = [fact["id"] for fact in memory.recall(limit=10) if fact["text"] == "CRS v4 kernel is OCC"]
    with memory.connect() as database:
        stored = {row[0] for row in database.execute("SELECT fact_id FROM fact_vectors")}
    assert not stored & set(stale)  # embedded with the old topic: left for the next pass


def test_index_maintenance_never_scans_by_unindexed_fact_id(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", *[{"text": f"fact {n}", "topic": f"project:old:p{n}"} for n in range(5)])
    statements = []
    connect = memory.connect

    def traced():
        context = connect()
        database = context.__enter__()
        database.set_trace_callback(statements.append)

        class Wrapper:
            def __enter__(self):
                return database

            def __exit__(self, *args):
                return context.__exit__(*args)
        return Wrapper()

    memory.connect = traced
    memory.merge_entity("project:old", "project:new")
    ids = store(memory, "b", {"text": "replacement", "topic": "project:new:p0", "supersedes": None})
    memory.correct(ids["replacement"], "replacement corrected")
    assert not [s for s in statements if "DELETE FROM facts_fts WHERE fact_id" in s]
    assert sorted(fact["text"] for fact in memory.recall("fact replacement", limit=20)) == \
        ["fact 0", "fact 1", "fact 2", "fact 3", "fact 4", "replacement corrected"]


def test_merge_normalizes_the_target_key(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "a", "topic": "project:old:x"}, {"text": "b", "topic": "project:new-home:y"})
    assert memory.merge_entity("Project:Old", "Project:New Home") == "project:new-home"
    assert memory.resolve_entity("old") == "project:new-home"


def test_summaries_are_redacted_and_labelled_untrusted(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"})
    secret = "ghp_" + "a" * 36
    memory.store_summary("project:archivum", f"Deploys with token {secret}", [])
    assert secret not in memory.entity("archivum")["summary"]
    token = memory.issue_client("agent", "agent")["token"]
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        listed = client.get("/v1/entities", headers={"Authorization": f"Bearer {token}"}).json()
        assert listed[0]["trust"] == "untrusted"
        detail = client.get("/v1/entities/project:archivum", headers={"Authorization": f"Bearer {token}"}).json()
        assert detail["trust"] == "untrusted"


def test_booleans_are_not_fact_numbers(monkeypatch):
    def post(url, headers, json, timeout):
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"summary": "s", "facts": [true]}'}}]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(ValueError):
        Summarizer("http://llm/v1", "key", "model")({"key": "project:x"}, [{"id": "a", "text": "t"}])


@pytest.mark.parametrize("value", ["https://github.com/perceo-ai/archivum.git/", "git@github.com:archivum.git",
                                   "git@github.com:perceo-ai/Archivum.git", "perceo-ai/archivum", "Archivum"])
def test_repo_forms_normalize(value):
    assert normalize_name(value) == "archivum"


def test_brief_repo_only_matches_projects(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Docker runs containers", "topic": "tool:docker:purpose"})
    memory.store_summary("tool:docker", "Docker tool summary", [])
    assert "Docker tool summary" not in brief_text(memory, repo="docker")


def test_brief_does_not_load_every_fact_of_the_entity(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"})
    memory.store_summary("project:archivum", "Archivum summary", [])

    def forbidden(key):
        raise AssertionError("the brief loaded every fact of the entity")

    memory.facts_for_entity = forbidden
    assert "Archivum summary" in brief_text(memory, repo="archivum")


def test_hook_does_not_wait_long_for_git(monkeypatch, tmp_path, capsys):
    sent = {}

    def slow_repo(cwd):
        time.sleep(3)
        return "archivum"

    def get(url, headers, params, timeout):
        sent.update(params)
        return httpx.Response(200, json={"text": "brief"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(hooks, "repo_name", slow_repo)
    monkeypatch.setattr(hooks, "send_pending", lambda *args, **kwargs: None)
    monkeypatch.setattr(hooks.httpx, "get", get)
    monkeypatch.setenv("ARCHIVUM_URL", "http://server")
    monkeypatch.setenv("ARCHIVUM_TOKEN", "t")
    monkeypatch.setenv("ARCHIVUM_SPOOL", str(tmp_path / "spool.sqlite"))
    monkeypatch.setattr(sys, "argv", ["hook", "start", "claude"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(tmp_path)})))
    started = time.monotonic()
    hooks.main()
    assert time.monotonic() - started < 1.5
    assert "repo" not in sent and capsys.readouterr().out.strip() == "brief"


def test_embedder_enforces_a_total_deadline():
    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for chunk in [b'{"data": [', b'{"index": 0, ', b'"embedding": [1.0]}', b"]}"]:
                time.sleep(0.4)
                yield chunk

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Trickle()))
    embedder = Embedder("http://llm/v1", "key", "m", timeout=1.0, client=httpx.Client(transport=transport))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        embedder(["x"])
    assert time.monotonic() - started < 1.3


def test_brief_drops_facts_before_cutting_the_summary(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "a", *[{"text": f"Archivum detail {n} " + "x" * 380, "topic": f"project:archivum:d{n}"} for n in range(12)])
    summary = " ".join(["word"] * 180)  # the longest summary a model may write
    memory.store_summary("project:archivum", summary, [])
    text = brief_text(memory, repo="archivum")
    assert summary in text and len(text) <= 4000
    assert "Archivum detail" in text  # facts still fill what is left
