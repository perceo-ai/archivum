"""The index for search by meaning: new and just reworded facts first, a little between the texts, never without a limit."""
from types import SimpleNamespace

import pytest

from archivum_v2 import cleanup
from archivum_v2.api import embed_pending, worker_cycle
from archivum_v2.memory import Memory


class Clock:
    """Time passes only when the model works."""

    def __init__(self, monkeypatch):
        self.now = 0
        monkeypatch.setattr("archivum_v2.api.time", SimpleNamespace(monotonic=lambda: self.now))


class Embedder:
    model = "fake"

    def __init__(self, clock=None, seconds=10, broken=False):
        self.clock, self.seconds, self.broken, self.calls = clock, seconds, broken, []

    def __call__(self, texts, timeout=None):
        self.calls.append((self.clock and self.clock.now, texts))
        if self.clock:
            self.clock.now += self.seconds
        if self.broken:
            raise RuntimeError("no answer")
        return [[1.0, 0.0] for _ in texts]


def store(memory, name, *texts):
    memory.apply(memory.capture("claude", name, f"[2026-08-01T10:00:00.000Z] user: From Willow (agent manager). {name}"), [{"text": text} for text in texts])


def without_vector(memory):
    return [fact["text"] for fact in memory.facts_without_vectors("fake", 1000)]


def test_what_was_stored_last_comes_first_also_from_a_text_that_waited(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    waited = memory.capture("claude", "waited", "synthetic")
    store(memory, "recent", "Tidepool runs on basalt.")
    memory.apply(waited, [{"text": "Tidepool runs on juniper."}])
    assert without_vector(memory) == ["Tidepool runs on juniper.", "Tidepool runs on basalt."]


def test_facts_that_a_cleanup_reworded_come_before_all_others(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, "first", "The owner was informed that Tidepool runs on basalt.")
    store(memory, "second", "Orchard runs on juniper.")
    embed_pending(memory, Embedder())
    with memory.connect() as database:
        changes = cleanup.plan(database)
    cleanup.apply(memory, changes)
    store(memory, "third", "Meadow runs on granite.")
    assert without_vector(memory) == ["Tidepool runs on basalt.", "Meadow runs on granite."]


@pytest.fixture
def busy(tmp_path, monkeypatch):
    """A memory with many facts to index and more texts arriving than can be read, each of which takes 20 seconds."""
    memory, clock, read = Memory(tmp_path / "brain.sqlite"), Clock(monkeypatch), []
    store(memory, "old", "Tidepool runs on basalt.")
    with memory.connect() as database:  # quicker than storing them one by one
        source = database.execute("SELECT id FROM sources").fetchone()[0]
        database.executemany("INSERT INTO facts(id, text, recorded_at, source_id) VALUES (?, ?, '2026-08-01', ?)",
                             [(f"f{n}", f"Tidepool stone number {n} is basalt.", source) for n in range(2300)])
    memory.capture("claude", "text 0", "text 0")

    def model(text, candidates):
        read.append(clock.now)
        clock.now += 20
        memory.capture("claude", f"text {len(read)}", f"text {len(read)}")
        return []
    return memory, clock, read, model


def test_a_round_indexes_a_little_between_texts_and_never_without_limit(busy):
    memory, clock, read, model = busy
    embedder = Embedder(clock)
    memory.attach_embedder(embedder)
    worker_cycle(memory, model)
    end = read[-1] + 20
    between = [at for at, _ in embedder.calls if at < end]
    assert 3600 <= end <= 3640  # the round still ends after an hour
    assert 40 <= len(between) <= 60 and len(embedder.calls) - len(between) <= 9
    assert all(later - earlier >= 70 for earlier, later in zip(between, between[1:]))  # a minute of reading after each batch
    assert len(read) * 20 >= .8 * 3600


def test_when_the_index_is_complete_nothing_is_asked(busy):
    memory, clock, read, model = busy
    embed_pending(memory, Embedder())
    embedder = Embedder(clock)
    memory.attach_embedder(embedder)
    worker_cycle(memory, model)
    assert embedder.calls == [] and len(read) == 180


def test_a_failing_index_does_not_hold_up_the_reading(busy):
    memory, clock, read, model = busy
    embedder = Embedder(clock, seconds=60, broken=True)
    memory.attach_embedder(embedder)
    worker_cycle(memory, model)
    assert len(embedder.calls) == 2  # once between the texts, once at the end of the round
    assert len(read) == 177
