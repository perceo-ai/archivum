"""Texts with a person's messages are read first, and the others still get a fixed share of the turns."""
from datetime import datetime, timedelta, timezone

import pytest
from test_automatic import automatic, said

from archivum_v2.api import process_pending
from archivum_v2.automatic import is_from_agents
from archivum_v2.memory import Memory
from archivum_v2.reading_order import AGENT, AUTOMATIC, TYPED, ReadingOrder, group

AT = "2026-03-04T09:00:00.000Z"
AGENT_MESSAGE = ('Another Claude session sent a message while you were working:\n<cross-session-message from="uds:/tmp/a.sock" from-name="harbor-1">\n'
                 "The import is ready.\n</cross-session-message>\n\nThis came from another Claude session — not typed by your user.")
TASK = "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n</task-notification>"
NOTICE = "[SYSTEM NOTIFICATION - NOT USER INPUT]\nThis is an automated background-task event, NOT a message from the user.\n\n" + TASK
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


def source(name, kind="typed", hours=0.0, now=datetime(2026, 3, 4, 12, tzinfo=timezone.utc), processed=0, **options):
    text = {"typed": session("Hello"), "agent": session(TASK), "automatic": automatic()}[kind]
    return {"id": name, "scope_id": "private:owner", "kind": "session", "text": text, "attempts": 0, "processed": processed,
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
