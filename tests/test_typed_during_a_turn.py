"""Claude Code records a message typed while the agent works as an attachment. Shapes from 2.1.356 and 2.1.358; all text is made up."""
import json

import pytest

from archivum_v2.hooks import Spool, capture_all


def message(role, text, second):
    return {"type": role, "timestamp": f"2026-03-04T09:00:{second:02}Z", "message": {"role": role, "content": text}}


def queued(prompt, second=2, record=None, **attachment):
    """`prompt` typed during a turn. By default as an app that hosts the agent sends it, without saying who wrote it."""
    return {"type": "attachment", "timestamp": f"2026-03-04T09:00:{second:02}Z", "uuid": f"id-{second}", **(record or {}), "attachment": {
        "type": "queued_command", "commandMode": "prompt", "source_uuid": f"source-{second}", "prompt": prompt, **attachment}}


def write(transcript, *records):
    with transcript.open("a") as stream:
        stream.writelines(json.dumps(record) + "\n" for record in records)


@pytest.fixture
def chat(tmp_path):
    return Spool(tmp_path / "spool.sqlite"), tmp_path / "session.jsonl"


def stored(chat):
    return [row["text"] for row in chat[0].pending()]


@pytest.mark.parametrize("typed", [
    queued([{"type": "text", "text": "Use basalt instead."}], hostsOwnTurn=True),
    queued("Use basalt instead.", origin={"kind": "human"}),
    queued([{"type": "text", "text": "Use basalt instead."}, {"type": "image", "source": {"data": "aGVsbG8="}}], origin={"kind": "human"}),
])
def test_a_message_typed_during_a_turn_is_kept_in_its_place(chat, typed):
    spool, transcript = chat
    write(transcript, message("user", "Move the tide app.", 0), message("assistant", "Moving it.", 1), typed, message("assistant", "Moved to basalt.", 3))
    spool.capture("claude", "session", transcript)
    assert stored(chat) == ["[2026-03-04T09:00:00Z] user: Move the tide app.\n\n[2026-03-04T09:00:01Z] assistant: Moving it.\n\n"
                            "[2026-03-04T09:00:02Z] user: Use basalt instead.\n\n[2026-03-04T09:00:03Z] assistant: Moved to basalt."]


@pytest.mark.parametrize("other", [
    queued("from another agent", origin={"kind": "peer", "from": "x"}, isMeta=True),
    queued("from another agent", origin={"kind": "peer", "from": "x"}),
    queued("a reminder", isMeta=True),
    queued("a reminder", record={"isMeta": True}),
    queued("<task-notification>done</task-notification>", commandMode="task-notification", origin={"kind": "task-notification"}),
    queued("something new", commandMode="later"),
    queued("something new", origin={"kind": "something new"}),
    queued(None), queued(7), queued([]), queued([{"type": "image"}]), queued("  "), queued({"text": "odd"}),
    queued("odd", origin="human"),
    {"type": "attachment", "attachment": None}, {"type": "attachment", "attachment": {"type": "file", "prompt": "queued_command"}},
])
def test_nothing_else_is_taken_for_a_typed_message(chat, other, capsys):
    spool, transcript = chat
    write(transcript, message("user", "Move the tide app.", 0), other, message("assistant", "Moved.", 3))
    spool.capture("claude", "session", transcript)
    assert stored(chat) == ["[2026-03-04T09:00:00Z] user: Move the tide app.\n\n[2026-03-04T09:00:03Z] assistant: Moved."]
    assert capsys.readouterr().err == ""  # not counted as unreadable


def test_every_message_is_stored_once_over_many_captures(chat):
    spool, transcript = chat
    records = [message("user", "Move the tide app.", 0), queued("Use basalt.", 1), message("assistant", "Moved.", 2),
               message("user", "Thanks.", 3), queued("Use basalt.", 4), queued("And paint it.", 5), message("assistant", "Painted.", 6)]
    for record in records:
        write(transcript, record)
        for _ in range(2):
            capture_all(spool, "claude", "session", transcript)
    texts = [text for text in stored(chat)]
    assert [text.partition("] ")[2] for text in texts] == ["user: Move the tide app.", "user: Use basalt.", "assistant: Moved.", "user: Thanks.",
                                                            "user: Use basalt.", "user: And paint it.", "assistant: Painted."]


def test_a_session_begun_by_an_earlier_version_goes_on_without_repeats(chat, monkeypatch):
    spool, transcript = chat
    write(transcript, message("user", "Move the tide app.", 0), queued("typed before the update", 1), message("assistant", "Moved.", 2))
    with monkeypatch.context() as earlier:
        earlier.setattr("archivum_v2.hooks.typed_during_turn", lambda line: line)
        spool.capture("claude", "session", transcript)
    write(transcript, message("user", "Thanks.", 3), queued("typed after the update", 4))
    spool.capture("claude", "session", transcript)
    before, after = stored(chat)
    assert before == "[2026-03-04T09:00:00Z] user: Move the tide app.\n\n[2026-03-04T09:00:02Z] assistant: Moved."
    assert after == "[2026-03-04T09:00:03Z] user: Thanks.\n\n[2026-03-04T09:00:04Z] user: typed after the update"


def test_a_paused_message_is_never_stored(chat):
    spool, transcript = chat
    write(transcript, message("user", "Move the tide app.", 0))
    spool.capture("claude", "session", transcript)
    write(transcript, queued("typed while paused", 1))
    spool.capture("claude", "session", transcript, enabled=False)
    write(transcript, message("user", "Thanks.", 2))
    spool.capture("claude", "session", transcript)
    assert "typed while paused" not in str(stored(chat)) and len(stored(chat)) == 2


def test_secrets_in_it_are_cut(chat):
    spool, transcript = chat
    write(transcript, message("user", "Go.", 0), queued("password = correct-horse-battery", 1))
    spool.capture("claude", "session", transcript)
    assert "user: password" in stored(chat)[0] and "correct-horse" not in stored(chat)[0]
