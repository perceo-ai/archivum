import pytest

from archivum_v2.memory import Memory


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
