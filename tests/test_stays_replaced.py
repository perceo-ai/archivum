import pytest

from archivum_v2.memory import Memory


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def add(memory, name, *facts, at=None):
    text = f"[{at}] user: {name}" if at else f"user: {name}"
    memory.apply(memory.capture("claude", name, text), [dict(zip(("text", "topic", "occurred_at"), fact)) for fact in facts])


def texts(facts):
    return [fact["text"] for fact in facts]


RUNS_OLD = {"text": "Tide runs on basalt", "topic": "project:tide:host", "occurred_at": "2026-04-02"}


def replaced(memory):
    memory.apply(memory.capture("claude", "1", "[2026-04-02T10:00:00Z] user: x"), [RUNS_OLD])
    old = memory.recall()[0]["id"]
    memory.apply(memory.capture("claude", "2", "[2026-05-10T10:00:00Z] user: x"),
                 [{**RUNS_OLD, "text": "Tide runs on juniper", "occurred_at": "2026-05-10", "supersedes": old}])
    assert texts(memory.recall()) == ["Tide runs on juniper"]


def test_an_older_session_that_arrives_late_does_not_bring_a_replaced_fact_back(memory):
    replaced(memory)
    late = memory.capture("claude", "3", "[2026-04-12T10:00:00Z] user: x")
    memory.apply(late, [{**RUNS_OLD, "occurred_at": "2026-04-12"}])
    assert texts(memory.recall()) == ["Tide runs on juniper"]
    assert late in next(fact for fact in memory.history() if fact["text"] == RUNS_OLD["text"])["source_ids"]


@pytest.mark.parametrize("at", ["2026-06-01T10:00:00Z", None])
def test_a_replaced_fact_said_again_later_or_at_an_unknown_time_is_current(memory, at):
    replaced(memory)
    add(memory, "again", (RUNS_OLD["text"], RUNS_OLD["topic"], "2026-06-01"), at=at)
    assert set(texts(memory.recall())) == {"Tide runs on juniper", "Tide runs on basalt"}
