import asyncio
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app, embed_pending, worker_cycle
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory
from archivum_v2.search import rrf


def facts(memory, *items):
    """Store (text, topic, occurred_at) items from one source; return their ids in order."""
    source = memory.capture("test", f"source/{len(memory.sources())}", "synthetic")
    memory.apply(source, [{"text": text, "topic": topic, "occurred_at": occurred} for text, topic, occurred in items])
    by_text = {fact["text"]: fact["id"] for fact in memory.recall(limit=100)}
    return [by_text[text] for text, _, _ in items]


def texts(results):
    return [fact["text"] for fact in results]


def test_keyword_recall_finds_any_word_and_ranks_by_bm25(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory,
          ("The owner deploys Archivum with rsync", "project:archivum:deploy", None),
          ("Archivum stores memory in SQLite and deploys nightly backups", "project:archivum:storage", None),
          ("The owner likes coffee", "owner:drink", None))
    results = memory.recall("archivum deploys rsync")
    assert texts(results)[:2] == ["The owner deploys Archivum with rsync", "Archivum stores memory in SQLite and deploys nightly backups"]
    assert "The owner likes coffee" not in texts(results)
    assert all("score" in fact for fact in results)
    assert memory.last_recall_mode == "keyword"


def test_superseded_corrected_and_deleted_facts_leave_the_index(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    seattle, = facts(memory, ("Lives in Seattle", "owner:home-city", "2025-01-01"))
    later = memory.capture("test", "later", "moved")
    memory.apply(later, [{"text": "Lives in Portland", "topic": "owner:home-city", "occurred_at": "2026-01-01", "supersedes": seattle}])
    assert texts(memory.recall("Seattle")) == []
    portland = memory.recall("Portland")[0]["id"]
    memory.correct(portland, "Lives in Denver")
    assert texts(memory.recall("Portland")) == []
    assert texts(memory.recall("Denver")) == ["Lives in Denver"]
    memory.delete_source(later)
    assert texts(memory.recall("Portland")) == []


@pytest.mark.parametrize("query", ['"', 'a* NEAR -b', "::", "", "OR AND NOT", "(unclosed"])
def test_operator_characters_in_query_are_safe(tmp_path, query):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory, ("Owner uses NEAR protocol notes", "tool:near:notes", None))
    assert isinstance(memory.recall(query), list)


def test_time_window_filters_by_occurred_at(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory,
          ("Flight to Tokyo booked", "owner:travel-tokyo", "2027-01-10"),
          ("Flight to Paris booked", "owner:travel-paris", "2026-06-01"),
          ("Flight preferences: aisle seat", "owner:flight-seat", None))
    assert texts(memory.recall("flight", since="2026-12-01")) == ["Flight to Tokyo booked"]
    assert texts(memory.recall("flight", until="2026-12-01")) == ["Flight to Paris booked"]
    assert len(memory.recall("flight")) == 3


def test_index_is_rebuilt_for_existing_databases(tmp_path):
    path = tmp_path / "brain.sqlite"
    memory = Memory(path)
    facts(memory, ("The owner likes tea", "owner:drink", None))
    with memory.connect() as database:
        database.execute("DROP TABLE facts_fts")
    assert texts(Memory(path).recall("tea")) == ["The owner likes tea"]


# Hybrid recall. The fake embedder maps words to concept axes, so paraphrases share a vector.
CONCEPTS = {"flight": 0, "flights": 0, "plane": 0, "airplane": 0, "fly": 0, "trip": 0,
            "tokyo": 1, "japan": 1, "coffee": 2, "espresso": 2, "deploy": 3, "deploys": 3, "ship": 3, "release": 3}


class FakeEmbedder:
    model = "fake-embed"

    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def __call__(self, texts, timeout=None):
        self.calls.append((list(texts), timeout))
        if self.fail:
            raise httpx.ConnectError("embedding endpoint down")
        vectors = []
        for text in texts:
            vector = [0.0] * 4
            for word in re.findall(r"\w+", text.lower()):
                if word in CONCEPTS:
                    vector[CONCEPTS[word]] += 1.0
            vectors.append(vector)
        return vectors


def embedded(tmp_path, *items, embedder=None):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.attach_embedder(embedder or FakeEmbedder())
    ids = facts(memory, *items) if items else []
    embed_pending(memory, memory.embedder)
    return memory, ids


def test_rrf_orders_by_combined_rank():
    fused = rrf([["a", "b", "c"], ["c", "a", "d"]])
    assert [key for key, _ in fused] == ["a", "c", "b", "d"]
    assert fused[0][1] == pytest.approx(1 / 61 + 1 / 62)
    assert fused[3][1] == pytest.approx(1 / 63)


def test_hybrid_recall_finds_a_paraphrase_keyword_misses(tmp_path):
    memory, _ = embedded(tmp_path,
                         ("Booked JL1 to Tokyo for January", "owner:travel-tokyo", "2027-01-10"),
                         ("The owner drinks espresso daily", "owner:drink", None))
    assert memory.keyword_ranked("airplane japan") == []
    results = memory.recall("airplane japan")
    assert texts(results)[0] == "Booked JL1 to Tokyo for January"
    assert "The owner drinks espresso daily" not in texts(results)
    assert memory.last_recall_mode == "hybrid"
    assert memory.recall("airplane japan", mode="keyword") == [] and memory.last_recall_mode == "keyword"


def test_unreachable_embedder_falls_back_to_keyword_and_says_so(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory, ("The owner drinks espresso daily", "owner:drink", None))
    down = FakeEmbedder(fail=True)
    memory.attach_embedder(down)
    assert texts(memory.recall("espresso")) == ["The owner drinks espresso daily"]
    assert memory.last_recall_mode == "keyword"
    assert down.calls[-1][1] == 1.0  # the query embedding waits at most a second
    token = memory.issue_client("owner", "owner")["token"]
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        response = client.get("/v1/facts", params={"q": "espresso"}, headers={"Authorization": f"Bearer {token}"})
        assert isinstance(response.json(), list)
        assert response.headers["X-Archivum-Recall-Mode"] == "keyword"


def test_superseded_fact_drops_out_of_vector_results(tmp_path):
    memory, (tokyo,) = embedded(tmp_path, ("Flight to Tokyo booked", "owner:next-trip", "2026-12-01"))
    later = memory.capture("test", "later", "changed plans")
    memory.apply(later, [{"text": "Booked a plane to Japan, Osaka this time", "topic": "owner:next-trip",
                          "occurred_at": "2026-12-05", "supersedes": tokyo}])
    embed_pending(memory, memory.embedder)
    results = memory.recall("airplane japan")
    assert "Flight to Tokyo booked" not in texts(results)
    assert texts(results) == ["Booked a plane to Japan, Osaka this time"]
    assert memory.last_recall_mode == "hybrid"
    assert tokyo not in memory.vectors.search([0.0, 1.0, 0.0, 0.0])


def test_worker_embeds_new_facts_after_extraction(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    memory.capture("test", "trip", "I fly to Tokyo")
    worker_cycle(memory, lambda text, candidates: [{"text": "Owner flies to Tokyo", "topic": "owner:trip"}])
    assert memory.facts_without_vectors(embedder.model, 10) == []
    assert any("owner:trip Owner flies to Tokyo" in batch for batch, _ in embedder.calls)
    assert texts(memory.recall("airplane japan")) == ["Owner flies to Tokyo"]


def test_vector_backfill_does_not_batch_company_and_private_text(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    private = memory.capture("manual", "private", "Private trip")
    memory.apply(private, [{"text": "Private flight to Tokyo", "topic": "owner:trip"}])
    company = memory.capture("manual", "company", "Company trip", scope_id="company")
    memory.apply(company, [{"text": "Company flight to Osaka", "topic": "project:hexera:trip"}], scope_id="company")

    embed_pending(memory, embedder)

    assert embedder.calls
    embedded_texts = [text for batch, _ in embedder.calls for text in batch]
    assert embedded_texts == ["owner:trip Private flight to Tokyo"]
    assert memory.facts_without_vectors(embedder.model, 10, scope_id="company")[0]["text"] == "Company flight to Osaka"


def test_vector_backfill_embeds_company_text_only_with_provider_approval(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    private = memory.capture("manual", "private", "Private trip")
    memory.apply(private, [{"text": "Private flight to Tokyo", "topic": "owner:trip"}])
    company = memory.capture("manual", "company", "Company trip", scope_id="company")
    memory.apply(company, [{"text": "Company flight to Osaka", "topic": "project:hexera:trip"}], scope_id="company")

    embed_pending(memory, embedder, company_provider_approved=True)

    embedded_texts = [text for batch, _ in embedder.calls for text in batch]
    assert embedded_texts == [
        "owner:trip Private flight to Tokyo",
        "project:hexera:trip Company flight to Osaka",
    ]
    assert memory.facts_without_vectors(embedder.model, 10, scope_id="company") == []


def test_company_recall_reports_keyword_when_no_company_vectors_exist(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    private = memory.capture("manual", "private", "Private trip")
    memory.apply(private, [{"text": "Private flight to Tokyo", "topic": "owner:trip"}])
    embed_pending(memory, embedder)
    company = memory.capture("manual", "company", "Company trip", scope_id="company")
    memory.apply(company, [{"text": "Company flight to Osaka", "topic": "project:hexera:trip"}], scope_id="company")

    assert texts(memory.recall("Osaka", scope_id="company")) == ["Company flight to Osaka"]
    assert memory.last_recall_mode == "keyword"


def test_company_query_embeddings_require_provider_approval(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    company = memory.capture("manual", "company", "Company trip", scope_id="company")
    memory.apply(company, [{"text": "Company flight to Osaka", "topic": "project:hexera:trip"}], scope_id="company")
    company_id = memory.recall("Osaka", scope_id="company")[0]["id"]
    memory.store_vectors(embedder.model, [(company_id, [1.0, 0.0, 0.0, 0.0], "project:hexera:trip")])

    assert memory.recall("airplane", scope_id="company") == []
    assert embedder.calls == []
    memory.company_provider_approved = True

    assert texts(memory.recall("airplane", scope_id="company")) == ["Company flight to Osaka"]
    assert embedder.calls[-1][0] == ["airplane"]
    assert memory.last_recall_mode == "hybrid"


def test_loaded_vector_snapshot_survives_another_scope_load(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    embedder = FakeEmbedder()
    memory.attach_embedder(embedder)
    private = memory.capture("manual", "private", "Private trip")
    memory.apply(private, [{"text": "Private flight to Tokyo", "topic": "owner:trip"}])
    company = memory.capture("manual", "company", "Company trip", scope_id="company")
    memory.apply(company, [{"text": "Company flight to Osaka", "topic": "project:hexera:trip"}], scope_id="company")
    private_id = memory.recall("Tokyo")[0]["id"]
    company_id = memory.recall("Osaka", scope_id="company")[0]["id"]
    memory.store_vectors(
        embedder.model,
        [
            (private_id, [0.0, 1.0, 0.0, 0.0], "owner:trip"),
            (company_id, [1.0, 0.0, 0.0, 0.0], "project:hexera:trip"),
        ],
    )

    company_vectors = memory.vectors.load(memory, scope_id="company")
    memory.vectors.load(memory)

    assert company_vectors.search([1.0, 0.0, 0.0, 0.0]) == [company_id]


def test_named_entity_boosts_but_does_not_filter(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory,
          ("Deploys of Archivum run rsync to this VM", "machine:perceo-control:deploy", None),
          ("The repo uses SQLite with FTS5", "project:archivum:storage", None),
          ("The owner likes coffee", "owner:drink", None),
          ("Hexera deploys with Docker", "project:hexera:deploy", None))
    results = texts(memory.recall("how is archivum deployed"))
    assert "Deploys of Archivum run rsync to this VM" in results
    assert results.index("The repo uses SQLite with FTS5") < results.index("Hexera deploys with Docker")
    assert "The owner likes coffee" not in results


def test_explicit_entity_filters(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory,
          ("Deploys of Archivum run rsync to this VM", "machine:perceo-control:deploy", None),
          ("Archivum deploys nightly backups", "project:archivum:backup", None),
          ("Hexera deploys with Docker", "project:hexera:deploy", None))
    assert texts(memory.recall("deploys", entity="project:archivum")) == ["Archivum deploys nightly backups"]
    assert texts(memory.recall("", entity="machine:perceo-control")) == ["Deploys of Archivum run rsync to this VM"]
    assert memory.recall("deploys", entity="project:nothing") == []


def test_mcp_recall_passes_window_and_reports_mode(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    facts(memory,
          ("Flight to Tokyo booked", "owner:travel-tokyo", "2027-01-10"),
          ("Flight to Paris booked", "owner:travel-paris", "2026-06-01"))
    token = memory.issue_client("owner", "owner")["token"]
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        server = create_mcp("http://testserver", token, client)

        async def recall(arguments):
            return json.loads((await server.call_tool("recall", arguments))[0].text)

        result = asyncio.run(recall({"query": "flight", "since": "2026-12-01", "mode": "keyword"}))
        assert [fact["text"] for fact in result["facts"]] == ["Flight to Tokyo booked"]
        assert result["mode"] == "keyword"
        result = asyncio.run(recall({"query": "flight", "until": "2026-12-01"}))
        assert [fact["text"] for fact in result["facts"]] == ["Flight to Paris booked"]
