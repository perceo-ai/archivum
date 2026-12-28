"""Claude Code can write its last reply just after the Stop hook starts. Private capture waits for it briefly."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from archivum_v2 import hooks
from archivum_v2.hooks import Spool


class Session:
    def __init__(self, path):
        self.file, self.spool = path / "session.jsonl", path / "spool.sqlite"
        self.file.touch()

    def write(self, role, text, **fields):
        with self.file.open("a") as stream:
            stream.write(json.dumps({"type": role, "message": {"role": role, "content": text}, **fields}) + "\n")

    def stop(self, reply=None, agent="claude", **env):
        event = {"session_id": "s", "transcript_path": str(self.file), "cwd": str(self.file.parent), "last_assistant_message": reply}
        clean = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_")}
        # No server is configured, so what was captured stays in the spool.
        subprocess.run([sys.executable, "-m", "archivum_v2.hooks", "stop", agent], input=json.dumps(event), text=True, capture_output=True,
                       check=True, cwd=Path(__file__).parents[1], env={**clean, "ARCHIVUM_SPOOL": str(self.spool), **env})

    def captured(self):
        return [item["text"] for item in Spool(self.spool).pending()]


@pytest.fixture
def session(tmp_path):
    return Session(tmp_path)


def write_when_looked_for(session, monkeypatch, *message):
    """Write the message once the wait has found it missing, whatever the speed of this machine."""
    pause = time.sleep
    late = iter([message])

    def sleep(seconds):
        for arrived in late:
            session.write(*arrived)
        pause(seconds)
    monkeypatch.setattr(hooks.time, "sleep", sleep)


def test_a_late_reply_is_stored_with_its_own_turn(session):
    session.write("user", "question")
    seen = threading.Event()

    def reply():
        while not session.spool.exists():  # the hook has started, and creates its spool before it reads
            time.sleep(0.002)
        time.sleep(0.15)
        session.write("assistant", "answer")
        seen.set()
    threading.Thread(target=reply, daemon=True).start()
    session.stop("answer")
    assert seen.wait(5)
    assert session.captured() == ["user: question\n\nassistant: answer"]


def typed_meanwhile(text):
    return {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": text}}


def test_a_reply_that_repeats_the_one_before_a_message_typed_meanwhile_is_waited_for(session, monkeypatch):
    session.write("user", "question")
    session.write("assistant", "Done.")
    with session.file.open("a") as stream:
        stream.write(json.dumps(typed_meanwhile("again please")) + "\n")
    write_when_looked_for(session, monkeypatch, "assistant", "Done.")
    hooks.wait_for_reply(session.file, "Done.")
    assert len(session.file.read_text().splitlines()) == 4


def test_a_notice_after_the_reply_does_not_make_the_hook_wait(session, monkeypatch):
    session.write("user", "question")
    session.write("assistant", "Done.")
    notice = typed_meanwhile("a task finished")
    notice["attachment"]["commandMode"] = "task-notification"
    with session.file.open("a") as stream:
        stream.write(json.dumps(notice) + "\n")
    monkeypatch.setattr(hooks.time, "sleep", lambda seconds: pytest.fail("waited"))
    hooks.wait_for_reply(session.file, "Done.")


def test_a_reply_that_never_arrives_costs_only_the_wait_and_is_kept_for_the_next_stop(session):
    session.write("user", "question")
    session.stop("answer")
    assert session.captured() == ["user: question"]
    session.write("assistant", "answer")
    session.write("user", "next question")
    session.write("assistant", "next answer")
    session.stop("next answer")
    assert session.captured() == ["user: question", "assistant: answer\n\nuser: next question\n\nassistant: next answer"]


def waited(session, reply):
    begun = time.monotonic()
    hooks.wait_for_reply(session.file, reply)
    return time.monotonic() - begun


def test_the_wait_ends_as_soon_as_the_reply_is_there(session, monkeypatch):
    monkeypatch.setattr(hooks, "REPLY_WAIT_SECONDS", 30)
    session.write("assistant", "answer")
    session.write("user", "same question again")  # an equal reply to an earlier turn is not this one
    write_when_looked_for(session, monkeypatch, "assistant", "answer")
    assert waited(session, "answer") < 10
    assert session.file.read_text().count("answer") == 2


def test_a_prompt_with_the_same_words_is_not_the_reply(session, monkeypatch):
    monkeypatch.setattr(hooks, "REPLY_WAIT_SECONDS", 0.1)
    session.write("user", "ok")
    assert waited(session, "ok") >= 0.1


@pytest.mark.parametrize("reply, record", [({"not": "text"}, {}), ("answer", {"type": "response_item", "payload": None})])
def test_unexpected_shapes_never_stop_the_hook(session, monkeypatch, reply, record):
    monkeypatch.setattr(hooks, "REPLY_WAIT_SECONDS", 0.1)
    with session.file.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    hooks.wait_for_reply(session.file, reply)


def test_the_wait_is_short(session, monkeypatch):
    assert hooks.REPLY_WAIT_SECONDS <= 0.5
    monkeypatch.setattr(hooks, "REPLY_WAIT_SECONDS", 0.1)
    session.write("user", "question")
    assert 0.1 <= waited(session, "answer") < 5


@pytest.mark.parametrize("reply, last", [
    ("answer", "answer"),
    ("first part\n\nanswer", "answer"),  # one message written as several records
    (None, None),
    ("", None),
])
def test_nothing_waits_when_no_reply_is_missing(session, monkeypatch, reply, last):
    monkeypatch.setattr(hooks.time, "sleep", lambda seconds: pytest.fail("waited"))
    session.write("user", "question")
    if last:
        session.write("assistant", last)
        with session.file.open("a") as stream:
            stream.write(json.dumps({"type": "system", "subtype": "note"}) + "\n")
    hooks.wait_for_reply(session.file, reply)


def test_a_missing_transcript_is_left_to_capture_to_report(session):
    session.file.unlink()
    hooks.wait_for_reply(session.file, "answer")


def run_stop(session, monkeypatch, agent="claude", **env):
    """`main` in this process, returning the replies it waited for."""
    calls = []
    monkeypatch.setattr(hooks, "wait_for_reply", lambda path, reply: calls.append(reply))
    for name in [name for name in os.environ if name.startswith("ARCHIVUM_")]:
        monkeypatch.delenv(name)
    for name, value in {"ARCHIVUM_SPOOL": str(session.spool), **env}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["hooks", "stop", agent])
    event = {"session_id": "s", "transcript_path": str(session.file), "last_assistant_message": "answer"}
    monkeypatch.setattr(hooks.json, "load", lambda stream: event)
    hooks.main()
    return calls


def test_only_unpaused_private_claude_stops_wait(session, monkeypatch):
    session.write("user", "question")
    assert run_stop(session, monkeypatch) == ["answer"]
    assert run_stop(session, monkeypatch, agent="codex") == []
    assert run_stop(session, monkeypatch, ARCHIVUM_OFF="1") == []
    assert run_stop(session, monkeypatch, ARCHIVUM_OFF="", ARCHIVUM_SCOPE="company") == []
