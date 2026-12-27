"""When captures only pile up on this machine, the person at the keyboard must see it."""
import io
import json
import sqlite3

import httpx
import pytest

from archivum_v2 import hooks


class Desk:
    """Runs the hooks in this process, with a server that answers as told and a clock that can be moved."""

    def __init__(self, folder, monkeypatch, capsys):
        self.monkeypatch, self.capsys = monkeypatch, capsys
        self.spool, self.transcript = folder / "spool.sqlite", folder / "session.jsonl"
        self.now, self.answer, self.said = 1_000_000.0, 202, 0
        for name in ("ARCHIVUM_OFF", "ARCHIVUM_SCOPE", "ARCHIVUM_SESSION_SEARCH", "ARCHIVUM_COMPANY_CAPTURE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("ARCHIVUM_SPOOL", str(self.spool))
        self.settings("http://server.test", "secret-token")
        monkeypatch.setattr(hooks, "wall_clock", lambda: self.now, raising=False)
        real = httpx.Client

        def respond(request):
            if isinstance(self.answer, Exception):
                raise self.answer
            if request.method == "GET":
                return httpx.Response(200, json={"text": "the brief"})
            return httpx.Response(self.answer, json={})

        monkeypatch.setattr(hooks.httpx, "Client", lambda **options: real(transport=httpx.MockTransport(respond), **options))
        monkeypatch.setattr(hooks.httpx, "get", lambda url, **options: real(transport=httpx.MockTransport(respond)).get(url, **options))

    def settings(self, url, token):
        self.monkeypatch.setenv("ARCHIVUM_URL", url)
        self.monkeypatch.setenv("ARCHIVUM_TOKEN", token)

    def run(self, operation, agent="claude"):
        if operation == "stop":
            self.said += 1
            with self.transcript.open("a") as stream:
                stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": f"private words {self.said}"}}) + "\n")
        event = {"session_id": "s1", "transcript_path": str(self.transcript), "cwd": ""}
        self.monkeypatch.setattr("sys.argv", ["hooks", operation, agent])
        self.monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        self.capsys.readouterr()
        hooks.main()
        return self.capsys.readouterr().out.strip()

    def warning(self, operation="stop", agent="claude"):
        out = self.run(operation, agent)
        return json.loads(out).get("systemMessage", "") if out.startswith("{") else ""


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    return Desk(tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("url,token", [("", ""), ("http://server.test", ""), ("", "secret-token")])
def test_a_missing_address_or_token_is_shown_at_once(desk, agent, url, token):
    desk.settings(url, token)
    shown = desk.warning(agent=agent)
    assert "address or token is missing" in shown and "1 " in shown and "installer" in shown
    assert "private words" not in shown and "secret-token" not in shown


def test_a_new_session_shows_it_to_the_person_and_the_agent(desk):
    desk.settings("", "")
    desk.run("stop")
    answer = json.loads(desk.run("start"))
    assert "address or token is missing" in answer["systemMessage"]
    assert answer["hookSpecificOutput"] == {"hookEventName": "SessionStart", "additionalContext": answer["systemMessage"]}


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_is_shown_at_once(desk, status):
    desk.answer = status
    shown = desk.warning()
    assert f"HTTP {status}" in shown and "token" in shown


def test_a_refused_capture_that_blocks_the_rest_is_shown_at_once(desk):
    desk.answer = 413
    assert "HTTP 413" in desk.warning()


@pytest.mark.parametrize("answer", [httpx.ConnectError("no route to secret-host"), 503])
def test_a_short_outage_is_quiet_and_a_long_one_is_shown(desk, answer):
    desk.answer = answer
    assert desk.run("stop") == "{}"
    desk.now += 3500
    assert desk.run("stop") == "{}" and desk.run("start") == ""
    desk.now += 200
    shown = desk.warning()
    assert "3 " in shown and "secret-host" not in shown


def test_a_warning_after_every_turn_would_be_noise(desk):
    desk.settings("", "")
    assert desk.warning()
    assert desk.run("stop") == "{}"
    assert desk.warning("start")  # each new session says it once
    desk.now += 3700
    assert desk.warning()


def test_an_upload_that_works_ends_it(desk):
    desk.answer = 503
    desk.run("stop")
    desk.now += 5000
    desk.answer = 202
    assert desk.run("stop") == "{}"
    desk.answer = 503
    assert desk.run("stop") == "{}"  # a new outage starts counting from now


def test_captures_kept_for_another_address_are_shown(desk):
    desk.answer = 503
    desk.run("stop")
    desk.answer = 202
    desk.settings("http://moved.test", "secret-token")
    assert desk.run("stop") == "{}"
    desk.now += 3700
    assert "another server address" in desk.warning()
    answer = json.loads(desk.run("start"))
    assert answer["hookSpecificOutput"]["additionalContext"].endswith("the brief")


def test_nothing_waiting_means_nothing_to_say(desk):
    assert desk.run("start") == "the brief"
    assert desk.run("stop") == "{}"
    desk.settings("", "")
    assert desk.run("start") == ""


def test_a_paused_session_says_nothing(desk):
    desk.settings("", "")
    desk.run("stop")
    desk.monkeypatch.setenv("ARCHIVUM_OFF", "1")
    assert desk.run("start") == "{}" and desk.run("stop") == "{}"


def test_a_warning_that_cannot_be_worked_out_never_stops_the_hook(desk):
    desk.settings("", "")
    desk.run("stop")
    with sqlite3.connect(desk.spool) as database:
        database.execute("DROP TABLE IF EXISTS delivery")
        database.execute("CREATE TABLE delivery (something_else TEXT)")
    assert desk.run("stop") == "{}"
