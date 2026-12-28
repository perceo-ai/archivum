from datetime import datetime, timedelta, timezone

import pytest

from archivum_v2.api import MAX_FAILURES, MIN_PIECE_CHARS, brief_text, process_pending
from archivum_v2.automatic import is_automatic
from archivum_v2.memory import Memory
from archivum_v2.reading_order import OTHERS_WAIT

WATCH = ("[Archductor watch] Your monitored chats changed:\n- garden-app · chat \"Fix the tide view\" (#12) finished its turn\n"
         "- garden-app · chat \"Review\" (#14) is waiting for input\n"
         "Read what happened (`archductor chat <workspace> --thread <id> --tail 3`), act if something needs nudging, and tell me briefly what matters.")
TARGETS = ("[Archductor watch] Your targets changed. You now monitor:\n- workspace garden-app (all chats)\n"
           "Take a quick look at their current state and tell me briefly where each stands.")


def turn(*messages):
    return "\n".join(f"[2026-03-04T09:0{index}:00.000Z] {role}: {text}" for index, (role, text) in enumerate(messages))


MARKED = "[Archductor] Sent automatically\n\n"


def automatic(opening=WATCH):
    return turn(("user", opening), ("assistant", "The tide view is fixed."))


@pytest.mark.parametrize("opening", [WATCH, TARGETS, MARKED + WATCH, MARKED + TARGETS, MARKED[:-1] + WATCH])
def test_known_automatic_messages_are_recognised(opening):
    assert is_automatic(automatic(opening))
    assert is_automatic(turn(("user", opening)))
    assert is_automatic(turn(("user", opening), ("assistant", "One."), ("user", WATCH), ("assistant", "Two.")))


@pytest.mark.parametrize("text", [
    turn(("user", "Paint the garden app green."), ("assistant", "Done.")),
    turn(("user", WATCH), ("assistant", "Fixed."), ("user", "Thanks. Use basalt from now on."), ("assistant", "Noted.")),
    turn(("user", "Use basalt."), ("assistant", "Noted."), ("user", WATCH), ("assistant", "Fixed.")),
    automatic(WATCH + "\nAlso move the tide app to basalt."),
    automatic(MARKED + "Name this chat."),
    automatic("Look at this:\n" + MARKED + WATCH),
    automatic(WATCH + " Also move the tide app to basalt."),
    automatic("Look at this:\n" + WATCH),
    automatic('Why do I get "[Archductor watch] Your monitored chats changed:"?'),
    automatic("[Archductor watch] Please move the tide app to basalt."),
    automatic(WATCH.replace("tell me briefly what matters", "tell me everything")),
    automatic(WATCH[:120] + " …[cut]"),
    automatic("The scheduled update: is it on?"),
    automatic("Archductor was updated and restarted. Continue where you stopped."),
    automatic("The Archductor update is done. Move the tide app to basalt."),
    automatic(WATCH) + "\nuser: a message without a time",
    turn(("assistant", "The rest of a long turn."), ("user", WATCH)),
    turn(("assistant", "The rest of a long turn.")),
    "no messages at all", WATCH, "",
    automatic("Scheduled update: we moved the launch to 14 May, and the garden app now uses basalt."),
    # Typed in one message with a pasted notice.
    automatic(WATCH + "\nassistant: The tide view is fixed.\nUse basalt from now on."),
    automatic(WATCH + "\n[pasted from chat] assistant: ok\nUse basalt from now on."),
    automatic(WATCH.replace("- garden-app · chat \"Review\"", "- also move the tide app to basalt from now on\n- garden-app · chat \"Review\"")),
    automatic(WATCH.replace("finished its turn\n", "finished its turn\u2028Use basalt from now on.\n")),
    automatic(WATCH.replace("Fix the tide view", "Fix\u2028Use basalt from now on.")),
    automatic(TARGETS.replace("(all chats)", "(all chats), and use basalt")),
])
def test_anything_else_is_read(text):
    assert not is_automatic(text)


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def said(at, text):
    return f"[{at}] user: {text}"


def capture(memory, name, text=None, waited=timedelta(), **options):
    """Store a text as if it had arrived `waited` ago."""
    text = text or (automatic(WATCH.replace("Review", name)) if name.startswith("watch") else said("2026-03-04T09:00:00Z", name))
    source = memory.capture("claude", name, text, **options)
    with memory.connect() as database:
        database.execute("UPDATE sources SET recorded_at = ? WHERE id = ?", ((datetime.now(timezone.utc) - waited).isoformat(), source))
    return source


class Reader:
    """Notes which text was read, and runs `during` while reading."""

    def __init__(self, memory, during=lambda name: None):
        self.memory, self.during, self.names = memory, during, []

    def __call__(self, text, candidates):
        name = next(source["external_id"] for source in self.memory.sources() if source["text"].endswith(text))
        self.names.append(name)
        self.during(name)
        return []


def test_automatic_turns_are_read_after_everything_else(memory):
    capture(memory, "watch 1", waited=timedelta(minutes=50))
    capture(memory, "watch 2", waited=timedelta(minutes=40))
    capture(memory, "chat 1", waited=timedelta(minutes=30))
    capture(memory, "restart", said("2026-03-04T09:00:00Z", "Archductor was updated and restarted. Continue where you stopped."), waited=timedelta(minutes=20))
    capture(memory, "chat 2", waited=timedelta(minutes=10))
    reader = Reader(memory)
    process_pending(memory, reader)
    assert reader.names == ["chat 1", "restart", "chat 2", "watch 1", "watch 2"]
    assert memory.pending() == []


def test_a_chat_that_arrives_meanwhile_goes_before_the_automatic_turns_left(memory):
    for number in range(3):
        capture(memory, f"watch {number}", waited=timedelta(minutes=30 - number))
    reader = Reader(memory, lambda name: name == "watch 0" and capture(memory, "chat"))
    process_pending(memory, reader)
    process_pending(memory, reader)
    assert reader.names == ["watch 0", "chat", "watch 1", "watch 2"]


def test_automatic_turns_are_read_in_the_order_they_arrived(memory):
    for number in range(2):
        capture(memory, f"watch {number}", waited=timedelta(minutes=30 - number))
    reader = Reader(memory, lambda name: name == "watch 0" and capture(memory, "watch 2"))
    process_pending(memory, reader)
    assert reader.names == ["watch 0", "watch 1", "watch 2"]


@pytest.mark.parametrize("waited, place", [(OTHERS_WAIT + timedelta(minutes=1), 2), (OTHERS_WAIT - timedelta(minutes=10), 9)])
def test_an_automatic_turn_that_waited_long_is_read_although_chats_keep_coming(memory, waited, place):
    capture(memory, "watch", waited=waited)
    reader = Reader(memory, lambda name: len(reader.names) < 9 and capture(memory, f"chat {len(reader.names)}"))
    capture(memory, "chat 0")
    process_pending(memory, reader)
    assert len(reader.names) == 10 and reader.names.index("watch") == place


def test_a_turn_that_becomes_overdue_during_a_round_is_read_in_that_round(memory, monkeypatch):
    capture(memory, "chat 0", waited=timedelta(minutes=100))
    capture(memory, "watch", waited=timedelta(minutes=90))
    for number in range(1, 5):
        capture(memory, f"chat {number}", waited=timedelta(minutes=9 - number))

    def later(name):
        if name == "chat 1":  # as if time had passed
            monkeypatch.setattr("archivum_v2.reading_order.OTHERS_WAIT", timedelta(minutes=80))

    reader = Reader(memory, later)
    process_pending(memory, reader)
    assert reader.names == ["chat 0", "chat 1", "watch", "chat 2", "chat 3", "chat 4"]


def test_failing_and_long_texts_do_not_starve_an_overdue_automatic_turn(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.PIECE_CHARS", 60)
    capture(memory, "failing", waited=OTHERS_WAIT + timedelta(minutes=3))
    capture(memory, "long", said("2026-03-04T09:00:00Z", "A long story about the tide app. " * 20), waited=OTHERS_WAIT + timedelta(minutes=2))
    watch = capture(memory, "watch", automatic(), waited=OTHERS_WAIT + timedelta(minutes=1))
    count, read = iter(range(1000)), []

    def model(text, candidates):
        if len(read) < 12:
            capture(memory, f"chat {next(count)}")  # another chat arrives with every request
        read.append(text)
        if text.endswith("failing"):
            raise ValueError("unreadable answer")
        return []

    process_pending(memory, model)
    assert memory.source_status(watch) == "done" and any("[Archductor watch]" in text for text in read[:4])


def test_each_waiting_turn_is_recognised_only_once_a_round(memory, monkeypatch):
    for number in range(10):
        capture(memory, f"watch {number}", waited=timedelta(minutes=30 - number))
    seen = []
    monkeypatch.setattr("archivum_v2.reading_order.is_automatic", lambda text: seen.append(text) or is_automatic(text))
    process_pending(memory, Reader(memory))
    assert len(seen) == 10 and memory.pending() == []


def test_an_overdue_automatic_turn_goes_after_two_chats_and_not_by_arrival(memory):
    capture(memory, "watch", waited=OTHERS_WAIT + timedelta(minutes=3))
    for number in range(3):
        capture(memory, f"chat {number}", waited=OTHERS_WAIT + timedelta(minutes=2 - number))
    reader = Reader(memory)
    process_pending(memory, reader)
    assert reader.names == ["chat 0", "chat 1", "watch", "chat 2"]


def test_only_waiting_that_can_be_read_now_holds_automatic_turns_back(memory):
    retried, company = capture(memory, "retried later"), capture(memory, "company", scope_id="company")
    memory.failure(retried, "extraction failed: ReadTimeout")
    memory.failure(retried, "extraction failed: ReadTimeout")
    for number in range(2):
        capture(memory, f"watch {number}")
    reader = Reader(memory)
    process_pending(memory, reader)
    assert reader.names == ["watch 0", "watch 1"]
    assert {source["id"] for source in memory.pending()} == {retried, company}


def test_a_chat_that_just_failed_does_not_hold_automatic_turns_back(memory):
    capture(memory, "chat")
    capture(memory, "watch")

    def fail(name):
        if name == "chat":
            raise ValueError("unreadable answer")

    reader = Reader(memory, fail)
    process_pending(memory, reader)  # the first retry is due at once, but only in the next round
    assert reader.names == ["chat", "watch"]


def test_only_private_session_turns_are_read_last(memory):
    capture(memory, "company", automatic(), waited=timedelta(minutes=3), scope_id="company")
    capture(memory, "note", automatic(), waited=timedelta(minutes=2), kind="manual")
    capture(memory, "chat", waited=timedelta(minutes=1))
    seen = []
    process_pending(memory, lambda text, candidates: seen.append(text) or [], company_provider_approved=True)
    assert seen == [automatic(), automatic(), said("2026-03-04T09:00:00Z", "chat")]


def test_a_text_at_the_retry_limit_is_still_tried_after_the_automatic_turns(memory):
    stuck = capture(memory, "stuck")
    for _ in range(MAX_FAILURES - 1):
        memory.failure(stuck, f"extraction failed: ReadTimeout in pieces of {MIN_PIECE_CHARS}")
    with memory.connect() as database:
        database.execute("UPDATE sources SET retry_at = NULL")
    capture(memory, "watch")
    reader = Reader(memory)
    process_pending(memory, reader)
    assert reader.names == ["watch", "stuck"]


# When the older turn is read last. The automatic turn is from 09:00, the chat from 18:00.
OLD = {"text": "The tide app runs on basalt", "topic": "project:tide:host", "occurred_at": "2026-03-04"}
NEW = {"text": "The tide app runs on juniper", "topic": "project:tide:host", "occurred_at": "2026-03-04"}


class Host:
    """Finds one fact in each text, proposes that it replaces the first known one, and confirms everything or nothing."""

    def __init__(self, approve):
        self.approve = approve

    def __call__(self, text, candidates):
        return [{**(OLD if "tide view" in text else NEW), "supersedes": candidates[0]["id"] if candidates else None}]

    def confirm(self, pairs):
        return ["It moved." if self.approve else None for _ in pairs]


def read_late(memory, approve):
    capture(memory, "watch", automatic(), waited=timedelta(minutes=30))
    capture(memory, "chat", said("2026-03-04T18:00:00Z", "I moved the app."), waited=timedelta(minutes=5))
    process_pending(memory, Host(approve))
    assert memory.pending() == [] and len(memory.history()) == 2


@pytest.mark.parametrize("approve", [True, False])
def test_an_older_turn_read_late_never_replaces_a_newer_fact(memory, approve):
    read_late(memory, approve)
    assert {fact["text"] for fact in memory.recall()} == ({NEW["text"]} if approve else {NEW["text"], OLD["text"]})
    assert [fact["text"] for fact in memory.history() if fact["supersedes"]] == ([NEW["text"]] if approve else [])


def test_an_older_turn_read_late_never_outranks_a_newer_fact(memory):
    read_late(memory, approve=False)
    order = [NEW["text"], OLD["text"]]
    assert [fact["text"] for fact in memory.recall()] == order
    assert [fact["text"] for fact in memory.recall(entity="project:tide")] == order
    assert [fact["text"] for fact in memory.facts_for_entity("project:tide")] == order
    assert [fact["text"] for fact in memory.recall("tide")][0] == NEW["text"]
    brief = brief_text(memory)
    assert brief.index(NEW["text"]) < brief.index(OLD["text"])


def test_a_newer_automatic_turn_outranks_an_older_chat_that_waited_longer(memory):
    capture(memory, "chat", said("2026-03-04T08:00:00Z", "I moved the app."), waited=timedelta(minutes=30))
    capture(memory, "watch", automatic(), waited=timedelta(minutes=20))
    process_pending(memory, lambda text, candidates: [OLD if "tide view" in text else NEW])
    assert [fact["text"] for fact in memory.recall()] == [OLD["text"], NEW["text"]]


def test_an_older_text_that_arrives_late_does_not_outrank_a_newer_fact(memory):
    capture(memory, "chat", said("2026-03-04T18:00:00Z", "I moved the app."))
    process_pending(memory, lambda text, candidates: [NEW])
    capture(memory, "watch", automatic())
    process_pending(memory, lambda text, candidates: [OLD])
    assert [fact["text"] for fact in memory.recall()] == [NEW["text"], OLD["text"]]


def test_facts_of_one_text_keep_their_order(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.PIECE_CHARS", 60)
    capture(memory, "watch", automatic())
    process_pending(memory, lambda text, candidates: [{"text": f"{len(memory.history())}, {n}", "topic": None} for n in range(3)])
    read = [fact["text"] for fact in memory.history()]
    assert len(read) > 6 and [fact["text"] for fact in memory.recall(limit=100)] == sorted(read, key=lambda text: [int(n) for n in text.split(", ")], reverse=True)


def test_a_text_is_never_dated_after_it_arrived(memory):
    source = capture(memory, "wrong clock", said("2999-01-01T00:00:00Z", "hello"), waited=timedelta(minutes=5))
    note = capture(memory, "note", "No time in here.", waited=timedelta(minutes=4))
    process_pending(memory, lambda text, candidates: [{"text": text, "topic": None}])
    for fact in memory.history():
        arrived = memory.source(fact["source_id"])["recorded_at"]
        assert fact["source_id"] in (source, note)
        assert abs(datetime.fromisoformat(fact["recorded_at"]) - datetime.fromisoformat(arrived)) < timedelta(seconds=1)


READ = "Read what happened (`archductor chat <workspace> --thread <id> --tail 3`), act if something needs nudging, and tell me briefly what matters."


@pytest.mark.parametrize("message", [
    *("[Archductor watch] Your monitored chats changed:\n- garden-app · chat " + line + "\n" + READ for line in (
        "(#4) is waiting for input", '"Docs" (#5) looks stalled (no progress for 10+ min)', '"Docs" (#5) looks stalled (no progress for 10+ min, in Bash)',
        "(#6) failed", "(#6) failed: usage limit reached (context 82% full)", '"Docs" (#5) finished its turn (context 82% full)\n- tide · chat (#6) failed')),
    "[Archductor watch] Your targets changed. You now monitor:\n- garden-app\nTake a quick look at their current state and tell me briefly where each stands.",
    "[Archductor watch] You are no longer monitoring anything.",
    MARKED + "Always run the tests.\n\nBe brief.\n\n[Archductor watch] You are no longer monitoring anything.",
    MARKED + WATCH + "\n\n<archductor_hidden_instruction>\nBe brief.\n</archductor_hidden_instruction>",
])
def test_every_watch_update_is_recognised(message):
    assert is_automatic(turn(("user", message), ("assistant", "Noted.")))


@pytest.mark.parametrize("message", [
    "[Archductor watch] You are no longer monitoring anything. Use basalt from now on.",
    "[Archductor watch] A wording of a later version.",
    MARKED + "[Archductor watch] A wording of a later version.",
    MARKED + WATCH + "\nAlso move the tide app to basalt.",
    MARKED + WATCH + "\n\n<archductor_hidden_instruction>\nBe brief.\n</archductor_hidden_instruction>\nAlso move the tide app to basalt.",
    "Always run the tests.\n\n[Archductor watch] You are no longer monitoring anything.",
    "[Archductor watch] Your monitored chats changed:\n- garden-app · chat (#6) failed\nMove the tide app.\n" + READ,
    "[Archductor] Sent by manager: Willow (chat #12)\n\n[Archductor watch] A wording of a later version.",
])
def test_what_a_person_may_have_added_is_not_automatic(message):
    assert not is_automatic(turn(("user", message), ("assistant", "Noted.")))
