import pytest

from archivum_v2.memory import Memory
from archivum_v2.api import brief_text


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def add(memory, name, *facts, at=None):
    text = f"[{at}] user: {name}" if at else f"user: {name}"
    memory.apply(memory.capture("claude", name, text), [dict(zip(("text", "topic", "occurred_at"), fact)) for fact in facts])


def texts(facts):
    return [fact["text"] for fact in facts]


OLD = ("The lamp server database is Postgres 14 on marlin", "project:lamp:database", "2026-05-02")
NEW = ("The lamp server had its database on marlin upgraded and now uses Postgres 16", "service:lamp-db:version", "2026-06-12")


@pytest.mark.parametrize("order", [(OLD, NEW), (NEW, OLD)])
def test_the_newer_of_two_facts_about_the_same_thing_comes_first(memory, order):
    for number, fact in enumerate(order):
        add(memory, str(number), fact)
    assert texts(memory.recall("which Postgres is the lamp database on marlin"))[:2] == [NEW[0], OLD[0]]


def test_a_dated_fact_comes_before_an_undated_one_about_the_same_thing(memory):
    add(memory, "a", NEW)
    add(memory, "b", (OLD[0], OLD[1], None))
    assert texts(memory.recall("which Postgres is the lamp database on marlin"))[0] == NEW[0]


def test_a_newer_fact_that_answers_less_of_the_question_does_not_move_up(memory):
    add(memory, "a", ("Lamp staging uses Redis 6 on basalt as its cache", "project:lamp:staging-cache", "2026-03-10"))
    add(memory, "b", ("Lamp production uses Redis 7 on basalt as its cache", "project:lamp:production-cache", "2026-03-15"))
    assert "staging" in texts(memory.recall("which Redis does lamp staging use"))[0]


def test_a_newer_fact_about_something_else_does_not_move_up(memory):
    add(memory, "a", ("The lamp error log is /var/log/lamp.log", "project:lamp:log", "2026-03-10"))
    add(memory, "b", ("The lamp was painted, and its error rate fell", "project:lamp:paint", "2026-04-10"))
    assert "/var/log" in texts(memory.recall("lamp error log"))[0]


def test_lists_and_briefs_go_by_when_things_happened_not_by_when_they_arrived(memory):
    add(memory, "new", ("The lamp glows amber", "project:lamp:colour", "2026-06-01"))
    add(memory, "late", ("The lamp was bought in Porto", "project:lamp:origin", "2025-01-01"))
    assert texts(memory.recall()) == texts(memory.facts_for_entity("project:lamp")) == ["The lamp glows amber", "The lamp was bought in Porto"]
    brief = brief_text(memory, repo="lamp")
    assert brief.index("amber") < brief.index("Porto")


def test_a_future_date_does_not_lead_the_list(memory):
    add(memory, "a", ("The owner flies to Tokyo", "owner:trip", "2099-01-10"))
    add(memory, "b", ("The owner likes tea", "owner:drink", None))
    assert texts(memory.recall()) == ["The owner likes tea", "The owner flies to Tokyo"]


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


def test_an_old_match_is_found_among_many_newer_facts_of_the_same_entity(memory):
    add(memory, "old", ("The lamp keeps its spare bulbs in drawer nine", "project:lamp:spares", "2025-01-01"))
    add(memory, "new", *((f"The lamp had visitor number {n}", f"project:lamp:visitor-{n}", "2026-06-01") for n in range(120)))
    assert "drawer nine" in texts(memory.recall("where are the spare bulbs of the lamp"))[0]
