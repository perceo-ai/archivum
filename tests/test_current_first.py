import zlib

import pytest

from archivum_v2 import memory as memory_module
from archivum_v2.api import brief_text, embed_pending
from archivum_v2.memory import Memory
from archivum_v2.search import adds_a_name, words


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


# An old fact that is still true, a question about it, and newer facts about something alike.
LOOK_ALIKES = [
    ("Zebrafin runs on host basalt", "project:zebrafin:host", "Which host does Zebrafin run on?", "Zebrafin worker {n} runs on host fir{n}"),
    ("The Harbor Map API listens on port 9000", "project:harbor-map:port", "Which port does the Harbor Map API listen on?", "The Harbor Map test API {n} listens on port 91{n}0"),
    ("Orchard backups are stored on marlin", "project:orchard:backups", "Where are the Orchard backups stored?", "The Orchard backups of branch {n} are stored on disk {n}"),
    ("Ada reviews the Moonbase releases", "person:ada:reviews", "Who reviews the Moonbase releases?", "Tester {n} reviews the Moonbase releases for screen size {n}"),
    ("Paper Kite uses Postgres 16", "project:paper-kite:database", "Which Postgres does Paper Kite use?", "Paper Kite plugin {n} uses Postgres 1{n}"),
    ("The certificate of Night Train expires in May", "project:night-train:certificate", "When does the certificate of Night Train expire?", "The certificate of Night Train mirror {n} expires in week {n}"),
]


def by_words(texts, timeout=None):
    """Embeddings in which texts that share words are close."""
    vectors = []
    for text in texts:
        vector = [0.0] * 256
        for word in words(text):
            vector[zlib.crc32(word.encode()) % 256] += 1.0
        vectors.append(vector)
    return vectors


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
@pytest.mark.parametrize("alike", [2, 8, 12])
def test_newer_facts_about_similar_things_do_not_push_the_answer_down(tmp_path, monkeypatch, alike, mode):
    def places():
        found = []
        for number, (text, _, question, _) in enumerate(LOOK_ALIKES):
            memory = memories[number]
            found.append(texts(memory.recall(question)).index(text) + 1)
            assert memory.last_recall_mode == mode
        return found

    memories = []
    for number, (text, topic, _, similar) in enumerate(LOOK_ALIKES):
        memories.append(Memory(tmp_path / f"{number}.sqlite"))
        add(memories[-1], "old", (text, topic, "2026-01-10"))
        add(memories[-1], "new", *((similar.format(n=n), f"{topic}-{n}", f"2026-05-{n:02}") for n in range(1, alike + 1)))
        if mode == "hybrid":
            monkeypatch.setattr(by_words, "model", "by-words", raising=False)
            memories[-1].attach_embedder(by_words)
            embed_pending(memories[-1], by_words)
    with_step = places()
    monkeypatch.setattr(memory_module, "prefer_newer", lambda query, facts: facts)
    without = places()
    assert all(place <= before for place, before in zip(with_step, without)), (with_step, without)
    assert sum(place == 1 for place in with_step) >= 4  # the others are lost to word matching, with or without this step


def test_one_newer_fact_about_a_named_relative_does_not_lead(memory):
    add(memory, "old", ("Zebrafin runs on host basalt", "project:zebrafin:host", "2026-01-10"))
    add(memory, "new", ("Zebrafin staging runs on host cedar", "project:zebrafin:staging-host", "2026-05-01"))
    assert texts(memory.recall("Which host does Zebrafin run on?")) == ["Zebrafin runs on host basalt", "Zebrafin staging runs on host cedar"]


def test_one_newer_fact_about_a_numbered_thing_does_not_lead(memory):
    text, topic, question, similar = LOOK_ALIKES[0]
    add(memory, "old", (text, topic, "2026-01-10"))
    add(memory, "new", (similar.format(n=1), f"{topic}-1", "2026-05-01"))
    assert texts(memory.recall(question)) == [text, similar.format(n=1)]


@pytest.mark.parametrize("number, version", [
    (0, "Zebrafin was moved and runs on host juniper"),
    (1, "The Harbor Map API listens on port 9200 since the switch"),  # a new number in place of an old one is a new value
    (4, "Paper Kite uses Postgres 17 after the upgrade"),
])
@pytest.mark.parametrize("day", ["2026-03-20", "2026-06-20"])
def test_a_new_version_leads_among_newer_facts_about_numbered_things(memory, number, version, day):
    text, topic, question, similar = LOOK_ALIKES[number]
    add(memory, "old", (text, topic, "2026-01-10"))
    add(memory, "others", *((similar.format(n=n), f"{topic}-{n}", f"2026-05-{n:02}") for n in range(1, 9)))
    add(memory, "version", (version, f"service:{topic.split(':')[1]}:now", day))
    found = texts(memory.recall(question))
    assert found.index(version) < found.index(text)


@pytest.mark.parametrize("new, another", [
    ("The lamp staging API listens on port 9100", True),
    ("The API of the lamp mirror listens on port 9100", True),
    ("The lamp API listens on port 9100", False),
    ("The lamp API now listens on port 9100, because the old one was taken", False),
    ("The lamp API was moved and listens on port 9100", False),
])
def test_a_name_put_into_the_same_sentence_means_another_thing(new, another):
    assert adds_a_name(new, "The lamp API listens on port 9000") is another


def test_a_new_version_leads_among_named_relatives(memory):
    add(memory, "a", ("The lamp API listens on port 9000", "project:lamp:port", "2026-03-10"))
    for number, name in enumerate(("staging", "guest", "backup")):
        add(memory, name, (f"The lamp {name} API listens on port 910{number}", f"project:lamp:{name}-port", "2026-05-10"))
    add(memory, "z", ("The lamp API listens on port 9200 since the switch", "project:lamp:new-port", "2026-06-10"))
    found = texts(memory.recall("Which port does the lamp API listen on?"))
    assert found.index("The lamp API listens on port 9200 since the switch") < found.index("The lamp API listens on port 9000")
