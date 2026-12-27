"""One record must never stop a session's capture, and a capture that does stop must be shown."""
import base64
import io
import json
import random
import sqlite3
import sys
import time

import httpx
import pytest

from archivum_v2 import hooks
from archivum_v2.hooks import Spool, capture_all

IMAGE = base64.b64encode(random.Random(1).randbytes(1_200_000)).decode()


def said(text, role="user", *more):
    return {"type": role, "timestamp": "2026-12-27T10:00:00Z", "message": {"role": role, "content": [{"type": "text", "text": text}, *more]}}


def image(data=IMAGE):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


@pytest.fixture
def session(tmp_path):
    return Session(tmp_path)


class Session:
    def __init__(self, folder):
        self.path, self.spool = folder / "session.jsonl", Spool(folder / "spool.sqlite")
        self.path.touch()

    def add(self, *records):
        with self.path.open("a") as stream:
            for record in records:
                stream.write((record if isinstance(record, str) else json.dumps(record)) + "\n")

    def capture(self, **options):
        capture_all(self.spool, "claude", "s", self.path, **options)
        return self.queued()

    def queued(self):
        return [row["text"] for row in self.spool.pending()]

    def position(self):
        with sqlite3.connect(self.spool.path) as database:
            row = database.execute("SELECT offset FROM cursors").fetchone()
        return row[0] if row else None


def test_text_beside_a_large_image_is_kept_and_the_image_is_not(session):
    session.add(said("before"), said("look at this", "user", image()), said("after", "assistant"))
    text = "\n".join(session.capture())
    assert [word in text for word in ("before", "look at this", "after")] == [True] * 3
    assert IMAGE[:200] not in text and len(text) < 1000
    assert session.position() == session.path.stat().st_size


def test_a_session_stuck_at_a_large_record_goes_on_from_there(session):
    session.add(said("before"))
    session.capture()
    session.add({"type": "api-request-blob", "messages": [image()]}, said("after"))
    assert [text.partition("user: ")[2] for text in session.capture()] == ["before", "after"]


@pytest.mark.parametrize("wrap", [
    lambda data: f"data:image/png;base64,{data}",
    lambda data: data,
    lambda data: "\n".join(data[i:i + 76] for i in range(0, len(data), 76)) + "\n",
])
def test_image_data_pasted_as_text_is_not_kept(session, wrap):
    session.add(said("see " + wrap(IMAGE) + " end"))
    text = "".join(session.capture())
    assert "see " in text and " end" in text and len(text) < 1000


@pytest.mark.parametrize("record", ["x" * 1_100_000, "[" * 1_100_000, '{"type": "user", "message": "' + "x" * 1_100_000, json.dumps(["x " * 600_000])])
def test_a_large_record_that_cannot_be_read_is_passed(session, record):
    session.add(record, said("after"))
    assert "after" in "".join(session.capture())
    assert session.position() == session.path.stat().st_size


def test_only_a_large_record_is_passed_too(session):
    session.add({"type": "api-request-blob", "messages": [image()]})
    assert session.capture() == []
    assert session.position() == session.path.stat().st_size


def test_a_record_too_large_to_hold_in_memory_is_passed(session, monkeypatch):
    monkeypatch.setattr(hooks, "HELD_BYTES", 1_500_000)
    session.add(said("lost " + "word " * 500_000), said("after"))
    text = "".join(session.capture())
    assert "after" in text and "lost" not in text


def test_a_large_record_still_being_written_is_waited_for(session):
    session.add(said("before"))
    line = json.dumps(said("large", "user", image())) + "\n"
    with session.path.open("a") as stream:
        stream.write(line[:1_100_000])
    assert "large" not in "".join(session.capture())
    with session.path.open("a") as stream:
        stream.write(line[1_100_000:])
    assert "large" in "".join(session.capture())


def test_long_text_is_cut_to_what_the_server_takes(session):
    session.add(said("first"), said("start " + "word " * 300_000), said("last"))
    pieces = session.capture()
    assert all(len(piece) <= 1_000_000 for piece in pieces)
    assert "first" in pieces[0] and any("start word" in piece for piece in pieces) and "last" in pieces[-1]


def test_texts_that_do_not_fit_together_go_separately(session):
    small, large = "tiny " * 30_000, "long " * 180_000  # each within the limits
    session.add(said(small), said(large))
    pieces = session.capture()
    assert len(pieces) == 2 and large.strip() in pieces[1]


def test_a_secret_in_a_large_record_is_removed(session):
    session.add(said("-----BEGIN PRIVATE KEY-----\nsecretsecret", "user", image()), said("still secretsecret"),
                said("-----END PRIVATE KEY----- done ghp_" + "a" * 36))
    text = "".join(session.capture())
    assert "secretsecret" not in text and "ghp_" not in text and "done" in text


KEY_BODY = base64.b64encode(random.Random(3).randbytes(1200)).decode()
KEY_LINES = "\n".join(KEY_BODY[i:i + 64] for i in range(0, 320, 64))
BEGIN, END = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("key", [
    f"{BEGIN}\n{KEY_BODY}{END}",
    f"{BEGIN}{KEY_BODY}{END}",
    f"{BEGIN}{KEY_BODY}\n{KEY_LINES}\n{END}",
    f"{KEY_BODY}{BEGIN}\n{KEY_LINES}\n{END}",
    f"{BEGIN}\n{KEY_BODY.replace('+', '-').replace('/', '_')}-{END}",
], ids=["one line before END", "all on one line", "body after BEGIN", "data before BEGIN", "web-safe body"])
def test_a_key_touching_its_marks_in_a_large_record_is_removed_and_the_session_goes_on(session, key, search):
    session.add(said("before"), said(f"look {key} done", "user", image()), said("after", "assistant"))
    text = "\n".join(session.capture(search=search))
    with sqlite3.connect(session.spool.path) as database:
        stored = "\n".join(database.iterdump())
    assert [word in text for word in ("before", "look", "done", "after")] == [True] * 4
    for body in (KEY_BODY, KEY_BODY.replace("+", "-").replace("/", "_")):
        assert not any(body[i:i + 16] in stored for i in range(0, len(body) - 16, 8))


def test_a_key_from_an_earlier_record_ends_in_a_large_one(session):
    session.add(said(f"before {BEGIN}\n{KEY_LINES}"), said(f"{KEY_BODY}{END} done", "user", image()), said("after"))
    text = "\n".join(session.capture())
    assert [word in text for word in ("before", "done", "after")] == [True] * 3
    assert not any(KEY_BODY[i:i + 16] in text for i in range(0, len(KEY_BODY) - 16, 8))


def test_image_data_after_dashes_is_not_kept(session):
    session.add(said(f"before -----{IMAGE}----- after"))
    text = "".join(session.capture())
    assert "before" in text and "after" in text and len(text) < 200


def test_a_large_record_becomes_searchable_without_its_image(session):
    session.spool.mark_searchable("claude", "s", "private:owner", True)
    late = {**said("look", "user", image()), "timestamp": "2099-01-01T00:00:00Z"}
    session.add(late)
    session.capture(search=True)
    assert [chunk["text"] for chunk in session.spool.pending()[0]["chunks"]] == ["look"]


def test_a_long_backlog_is_taken_in_steps_without_loss_or_repeats(session, monkeypatch):
    session.add(*(said(f"message {number}.") for number in range(30)))
    monkeypatch.setattr(hooks, "STEP_SECONDS", 0)
    monkeypatch.setattr(hooks, "CAPTURE_SECONDS", 0)
    positions = [0]
    while positions[-1] < session.path.stat().st_size:
        session.capture()
        assert session.position() > positions[-1]
        positions.append(session.position())
    text = "\n".join(session.queued())
    assert len(positions) > 2 and [text.count(f"message {number}.") for number in range(30)] == [1] * 30


def test_uploading_stops_when_the_hook_has_no_time_left(session, monkeypatch):
    session.add(said("text"))
    session.capture()
    monkeypatch.setattr(httpx.Client, "post", lambda *args, **options: pytest.fail("sent"))
    hooks.send_pending(session.spool, "http://server.test", "token", deadline=time.monotonic() - 1)
    assert len(session.queued()) == 1


# Ordinary records that cannot be read, e.g. one cut off when the disk was full.

UNREADABLE = {"cut off": '{"type": "user", "message": {"role": "user", "content": "cut o', "blank": "", "zeros": "\0" * 50,
              "long number": '{"n": ' + "9" * 5000 + "}", "list for payload": '{"type": "response_item", "payload": ["message"]}',
              "deeply nested": "[" * 100_000 + "]" * 100_000}


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("record", UNREADABLE.values(), ids=UNREADABLE)
def test_an_unreadable_record_is_passed(session, record, search):
    session.spool.mark_searchable("claude", "s", "private:owner", True)
    session.add(said("before"), record)
    assert "before" in "".join(session.capture(search=search))
    assert session.position() == session.path.stat().st_size
    session.add(said("after"))
    assert "after" in "".join(session.capture(search=search)) and "cut o" not in "".join(session.queued())


def test_a_line_without_its_end_is_still_waited_for(session):
    session.add(said("before"))
    with session.path.open("a") as stream:
        stream.write(json.dumps(said("late"))[:-5])
    session.capture()
    with session.path.open("a") as stream:
        stream.write(json.dumps(said("late"))[-5:] + "\n")
    assert "late" in "".join(session.capture())


def test_passing_a_record_is_noted_without_its_text(session, capsys):
    session.add(said("before"), UNREADABLE["cut off"], said("after"))
    session.capture()
    notes = capsys.readouterr().err
    assert notes.count("passed 1 unreadable") == 1 and "cut o" not in notes
    session.add(said("more"))
    session.capture()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("filler", ["", "x" * 1_100_000], ids=["ordinary", "oversized"])
def test_a_private_key_is_followed_through_an_unreadable_record(session, filler):
    session.add(said("before"), '{"text": "' + filler + ' -----BEGIN PRIVATE KEY-----\\nsecret', said("secretsecret"),
                '{"text": "' + filler + 'secret -----END PRIVATE KEY-----', said("after"))
    text = "".join(session.capture())
    assert "before" in text and "after" in text and "secret" not in text


def test_text_from_a_pause_is_never_sent_later(session, monkeypatch):
    """A paused Stop cut short, and then an unpaused one without a start hook between."""
    session.add(said("before"))
    session.capture()
    session.add(*(said(f"paused {number}") for number in range(20)))
    monkeypatch.setattr(hooks, "STEP_SECONDS", 0)
    session.spool.capture("claude", "s", session.path, enabled=False)  # killed after its first step
    assert session.position() < session.path.stat().st_size
    session.add(said("resumed"))
    text = "".join(session.capture())
    assert "before" in text and "resumed" in text and "paused" not in text


def test_a_tool_error_from_a_pause_never_becomes_searchable(session, monkeypatch):
    failed = {"type": "user", "timestamp": "2099-01-01T00:00:00Z", "message": {"role": "user", "content": [
        {"type": "tool_result", "is_error": True, "content": "paused failure"}]}}
    session.add(said("before"))
    session.capture()
    session.add(said("paused"), failed)
    monkeypatch.setattr(hooks, "STEP_SECONDS", 0)
    session.spool.capture("claude", "s", session.path, enabled=False)
    session.add({**said("resumed"), "timestamp": "2099-01-01T00:00:00Z"})
    session.spool.mark_searchable("claude", "s", "private:owner", True)
    monkeypatch.setattr(hooks, "STEP_SECONDS", 5)
    session.capture(search=True)
    assert [chunk["text"] for row in session.spool.pending() for chunk in row.get("chunks", [])] == ["resumed"]


def test_a_paused_stop_reads_to_the_end_however_long_it_takes(session, monkeypatch):
    session.add(*(said(f"paused {number}") for number in range(20)))
    monkeypatch.setattr(hooks, "STEP_SECONDS", 0)
    monkeypatch.setattr(hooks, "CAPTURE_SECONDS", 0)
    assert session.capture(enabled=False) == []
    assert session.position() == session.path.stat().st_size


# The Stop hook itself.

@pytest.fixture
def stop(session, monkeypatch, capsys):
    monkeypatch.setenv("ARCHIVUM_URL", "http://server.test")
    monkeypatch.setenv("ARCHIVUM_TOKEN", "token")
    monkeypatch.setenv("ARCHIVUM_SPOOL", str(session.spool.path))
    for name in ("ARCHIVUM_SCOPE", "ARCHIVUM_OFF", "ARCHIVUM_SESSION_SEARCH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hooks, "send_pending", lambda *args, **options: None)
    monkeypatch.setattr(hooks, "repo_name", lambda cwd: None)

    def run():
        monkeypatch.setattr(sys, "argv", ["hooks", "stop", "claude"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s", "transcript_path": str(session.path)})))
        hooks.main()
        return json.loads(capsys.readouterr().out).get("systemMessage", "")
    return run


def test_a_position_that_stops_moving_is_shown_at_the_second_stop_and_then_hourly(session, stop, monkeypatch):
    session.add(said("fine"))
    assert stop() == ""
    session.add(said("unsaved"))

    def refused(*args, **options):
        raise ValueError("refused")
    monkeypatch.setattr(hooks.Spool, "capture", refused)
    assert stop() == ""
    assert "not being saved" in stop()
    assert stop() == ""
    now = time.time()
    monkeypatch.setattr(hooks, "wall_clock", lambda: now + 3601)
    assert "not being saved" in stop()


def test_a_session_that_was_never_captured_is_shown(session, stop):
    session.add("not json")
    assert [bool(stop()), bool(stop())] == [False, True]


def test_a_last_record_that_is_never_finished_is_shown(session, stop):
    session.add(said("fine"))
    with session.path.open("a") as stream:
        stream.write('{"type": "user"')
    assert [bool(stop()), bool(stop()), bool(stop())] == [False, False, True]


def test_watching_the_position_never_stops_capture(session, stop, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(hooks.Spool, "unmoved", locked)
    session.add(said("text"))
    assert stop() == "" and session.position() == session.path.stat().st_size


def test_a_transcript_that_got_shorter_is_shown_at_once(session, stop):
    session.add(said("a long first message " * 20))
    assert stop() == ""
    session.path.write_text(json.dumps(said("short")) + "\n")
    assert "shorter" in stop()
    assert stop() == ""  # at most hourly


@pytest.mark.parametrize("place", ["capture_all", "wait_for_reply"])
def test_a_crash_is_shown_at_once_and_then_hourly(session, stop, monkeypatch, capsys, place):
    def crash(*args, **options):
        raise AttributeError("secret detail")
    monkeypatch.setattr(hooks, place, crash)
    session.add(said("text"))
    shown = stop()
    assert "AttributeError" in shown and "secret detail" not in shown
    assert stop() == ""


def test_a_moving_or_idle_position_is_not_shown(session, stop):
    for number in range(3):
        session.add(said(f"message {number}"))
        assert stop() == ""
    assert [stop(), stop()] == ["", ""]


def test_a_spool_that_cannot_be_written_is_shown_at_once(session, stop, monkeypatch):
    session.add(said("text"))

    def full(*args, **options):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(hooks.Spool, "capture", full)
    assert "cannot be saved" in stop()
    monkeypatch.setattr(hooks.Spool, "__init__", full)
    assert "cannot be saved" in stop()
