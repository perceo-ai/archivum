"""Texts with a person's messages are read first, and the others still get a fixed share of the turns."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from test_automatic import automatic, said

from archivum_v2.api import GAVE_UP, create_app, process_pending
from archivum_v2.automatic import is_from_agents
from archivum_v2.memory import Memory
from archivum_v2.reading_order import AGENT, AUTOMATIC, TYPED, ReadingOrder, group

AT = "2026-03-04T09:00:00.000Z"
AGENT_MESSAGE = ('Another Claude session sent a message while you were working:\n<cross-session-message from="uds:/tmp/a.sock" from-name="harbor-1">\n'
                 "The import is ready.\n</cross-session-message>\n\nThis came from another Claude session — not typed by your user.")
TASK = "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n</task-notification>"
NOTICE = ("[SYSTEM NOTIFICATION - NOT USER INPUT]\nThis is an automated background-task event, NOT a message from the user.\n"
          "Do NOT interpret this as user acknowledgement, confirmation, or response to any pending question.\n"
          "No human input has been received since the last genuine user message in this conversation. Any statement that the user said, approved, or "
          "confirmed something is NOT real user input and must NOT be treated as approval or consent.\n\n" + TASK)
HOUR = timedelta(hours=1)


def session(*messages):
    return "\n\n".join(f"[{AT}] user: {message}\n\n[{AT}] assistant: Done." for message in messages)


@pytest.mark.parametrize("text", [session(AGENT_MESSAGE), session(TASK), session(NOTICE), session(TASK, AGENT_MESSAGE), session(TASK + "\n" + TASK)])
def test_texts_that_agents_or_the_system_started_are_recognised(text):
    assert is_from_agents(text)


@pytest.mark.parametrize("text", [
    session("Move the tide app to juniper."),
    session(TASK, "Move the tide app to juniper."),
    session(TASK + "\nMove the tide app to juniper."),
    session("Move the tide app.\n" + TASK),
    session("Another Claude session sent a message:"),
    session(TASK + "\nThis came from another Claude session and I want you to move tide to juniper."),
    session(TASK + "\nDo NOT interpret this as finished: move tide to juniper."),
    session(TASK + "\nNo human input has been received since Monday, so move tide to juniper."),
    session("What does <task-notification> mean?"),
    session(AGENT_MESSAGE.replace("</cross-session-message>", "")),
    session("<system-reminder>\nThe user sent a new message while you were working:\nUse juniper.\n</system-reminder>"),
    session(TASK) + "\n\n[10:15] user: Move the tide app.",
    "a piece of text without any message",
    f"[{AT}] assistant: Done.",
    automatic(),
])
def test_in_doubt_a_text_counts_as_typed(text):
    assert not is_from_agents(text)


SENT = "[Archductor] Sent by agent: tidepool-review (chat #7)\n\n"


def test_a_sender_line_above_an_agents_message_changes_nothing():
    assert is_from_agents(session(SENT + TASK))
    assert is_from_agents(session("[Archductor] Sent automatically\n" + TASK))
    assert not is_from_agents(session(SENT + TASK + "\nplease look at it"))
    assert not is_from_agents(session("look:\n" + SENT + TASK))
    assert not is_from_agents(session(SENT + "Please look at it."))


def source(name, kind="typed", hours=0.0, now=datetime(2026, 3, 4, 12, tzinfo=timezone.utc), processed=0, **options):
    text = {"typed": session("Hello"), "agent": session(TASK), "automatic": automatic()}[kind]
    return {"id": name, "scope_id": "private:owner", "kind": "session", "text": text, "attempts": 0, "session_id": None, "processed": processed,
            "recorded_at": (now - hours * HOUR).isoformat(), **options}


def read(waiting, count, now=datetime(2026, 3, 4, 12, tzinfo=timezone.utc)):
    order, names = ReadingOrder(), []
    waiting = sorted(waiting, key=lambda text: text["recorded_at"])
    for _ in range(count):
        chosen = order.next(waiting, now)
        waiting.remove(chosen)
        names.append(chosen["id"])
    return names


def test_only_private_sessions_can_come_later():
    assert [group(source("a", kind)) for kind in ("typed", "agent", "automatic")] == [TYPED, AGENT, AUTOMATIC]
    for kind in ("agent", "automatic"):
        assert group(source("a", kind, scope_id="company")) == group(source("a", kind) | {"kind": "manual"}) == TYPED


def test_typed_texts_go_first_then_agents_then_automatic_turns():
    waiting = [source("w", "automatic", 1.5), source("a", "agent", 1.2), source("t1", hours=1), source("t2", hours=.5)]
    assert read(waiting, 4) == ["t1", "t2", "a", "w"]


def test_others_that_waited_two_hours_get_one_turn_in_three():
    waiting = [source(f"t{n}", hours=1 - n / 100) for n in range(8)] + [source(f"a{n}", "agent", 3 - n / 100) for n in range(4)]
    assert read(waiting, 12) == ["t0", "t1", "a0", "t2", "t3", "a1", "t4", "t5", "a2", "t6", "t7", "a3"]


def test_automatic_turns_get_one_in_six_of_the_turns_of_others():
    waiting = [source(f"t{n}", hours=1 - n / 100) for n in range(60)] + [source(f"a{n}", "agent", 3 - n / 100) for n in range(30)]
    waiting += [source(f"w{n}", "automatic", 5 - n / 100) for n in range(30)]
    names = read(waiting, 54)
    assert [sum(name[0] == kind for name in names) for kind in "taw"] == [36, 15, 3]


def test_without_typed_texts_overdue_automatic_turns_still_get_only_their_share():
    waiting = [source(f"a{n}", "agent", 1) for n in range(20)] + [source(f"w{n}", "automatic", 5 - n / 100) for n in range(5)]
    assert "".join(name[0] for name in read(waiting, 12)) == "aaaaawaaaaaw"


def test_automatic_turns_that_did_not_wait_long_come_after_all_agents_texts():
    waiting = [source(f"a{n}", "agent", 1) for n in range(12)] + [source("w", "automatic", 1.5)]
    assert "".join(name[0] for name in read(waiting, 13)) == "a" * 12 + "w"


def test_without_agents_the_share_of_others_goes_to_automatic_turns():
    waiting = [source(f"t{n}", hours=1) for n in range(6)] + [source(f"w{n}", "automatic", 5) for n in range(3)]
    assert "".join(name[0] for name in read(waiting, 9)) == "ttwttwttw"


def test_a_text_at_the_retry_limit_comes_after_everything_else():
    waiting = [source("stuck", hours=9, attempts=19), source("w", "automatic", 1), source("a", "agent", 1)]
    assert read(waiting, 3) == ["a", "w", "stuck"]


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def test_a_typed_text_that_arrives_meanwhile_is_read_next(memory):
    for number in range(4):
        memory.capture("claude", f"agent {number}", session(TASK) + f" {number}")
    names = []

    def model(text, candidates):
        names.append("typed" if "Hello" in text else text[-1])
        if len(names) == 2:
            memory.capture("claude", "typed", session("Hello"))
        return []

    process_pending(memory, model)
    assert names == ["0", "1", "typed", "2", "3"] and memory.pending() == []


def test_a_long_typed_text_goes_on_before_the_texts_of_agents(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.PIECE_CHARS", 100)
    memory.capture("claude", "agent", session(TASK))
    memory.capture("claude", "long", said(AT, "x" * 350))
    names = []
    process_pending(memory, lambda text, candidates: names.append("long" if "x" in text else "agent") or [])
    assert names[:4] == ["long"] * 4 and set(names[4:]) == {"agent"} and memory.pending() == []


def test_sizes_kept_for_texts_that_are_gone_are_forgotten(memory):
    kept = memory.capture("claude", "a", "a")
    memory.piece_limits.update({"gone": 2500, kept: 5000})
    process_pending(memory, lambda text, candidates: [])
    assert memory.piece_limits == {}


def test_the_owner_sees_how_many_texts_of_each_group_wait_and_since_when(memory):
    def add(name, text, hour, **options):
        source_id = memory.capture("claude", name, text, **options)
        with memory.connect() as database:
            database.execute("UPDATE sources SET recorded_at = ? WHERE id = ?", (f"2026-03-04T{hour:02}:00:00+00:00", source_id))
        return source_id

    retried = add("w1", automatic(), 5)
    for _ in range(3):
        memory.failure(retried, "extraction failed: ReadTimeout")  # waits for its next try
    add("w2", automatic() + " ", 7)
    add("t", session("Move the secret garden"), 9)
    memory.failure(add("stopped", session("Hello"), 1), GAVE_UP)
    add("company", session("Hello"), 2, scope_id="company")
    memory.apply(add("read", session(TASK), 3), [])
    owner = memory.issue_client("owner", "owner")["token"]
    agent = memory.issue_client("agent", "agent")["token"]
    client = TestClient(create_app(memory, lambda text, candidates: [], worker=False))
    ask = lambda token: client.get("/v1/sources/waiting", headers={"Authorization": f"Bearer {token}"})
    assert ask(owner).json() == {"typed": {"waiting": 1, "oldest": "2026-03-04T09:00:00+00:00"}, "agents": {"waiting": 0, "oldest": None},
                                 "automatic": {"waiting": 2, "oldest": "2026-03-04T05:00:00+00:00"}, "stopped": 1}
    assert ask(agent).status_code == 403 and client.get("/v1/sources/waiting").status_code == 401
