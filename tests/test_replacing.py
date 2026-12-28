import json

import httpx
import pytest
from fastapi.testclient import TestClient

from browser import Device, chromium, serve
from archivum_v2.api import create_app, process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.memory import Memory
from archivum_v2.replacing import happened_order, is_later, read_answers, session_times

OLD = {"text": "The tide app runs on basalt", "topic": "machine:basalt:tide-app", "occurred_at": "2026-03-04"}
NEW = {"text": "The tide app runs on juniper", "topic": "project:tide:host", "occurred_at": "2026-03-04"}


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def session(at, text="hello"):
    return f"[{at}] user: {text}" if at else f"user: {text}"


class Model:
    """Proposes that each fact replaces the first one it was shown, then answers the check."""

    def __init__(self, fact, approve=True):
        self.fact, self.approve, self.asked = fact, approve, []

    def __call__(self, text, candidates):
        return [{**self.fact, "supersedes": candidates[0]["id"] if candidates else None}]

    def confirm(self, pairs):
        self.asked.append(pairs)
        if isinstance(self.approve, Exception):
            raise self.approve
        return ["It moved." if self.approve else None for _ in pairs]


def add(memory, name, at, model):
    memory.capture("claude", name, session(at))
    process_pending(memory, model)
    assert not memory.pending()
    return model


def current(memory):
    return {fact["text"] for fact in memory.recall()}


def replace(memory, old_at="2026-03-04T09:00:00Z", new_at="2026-03-04T18:00:00Z", old=OLD, new=NEW, **options):
    add(memory, "old", old_at, Model(old))
    return add(memory, "new", new_at, Model(new, **options))


def test_a_later_fact_replaces_one_with_another_topic_on_the_same_day(memory):
    model = replace(memory)
    assert current(memory) == {NEW["text"]}
    assert model.asked == [[(OLD["text"], NEW["text"])]]
    kept = {fact["text"]: fact for fact in memory.history()}
    assert kept[NEW["text"]]["supersedes"] == kept[OLD["text"]]["id"]
    assert kept[NEW["text"]]["replaced_because"] == "It moved."


@pytest.mark.parametrize("old_at, new_at", [
    ("2026-03-04T18:00:00Z", "2026-03-04T09:00:00Z"),  # an older session that arrived later
    ("2026-03-04T09:00:00Z", "2026-03-04T09:00:00Z"),  # the same time
    (None, "2026-03-04T18:00:00Z"),
    ("2026-03-04T09:00:00Z", None),
])
def test_without_a_clearly_later_session_time_both_facts_stay_and_no_request_is_made(memory, old_at, new_at):
    model = replace(memory, old_at, new_at)
    assert current(memory) == {OLD["text"], NEW["text"]}
    assert model.asked == []


@pytest.mark.parametrize("approve", [False, httpx.ReadTimeout("slow")])
def test_an_unconfirmed_replacement_keeps_both_even_within_one_topic(memory, approve):
    replace(memory, new={**NEW, "topic": OLD["topic"]}, approve=approve)
    assert current(memory) == {OLD["text"], NEW["text"]}


def test_a_later_session_about_an_earlier_event_keeps_both(memory):
    replace(memory, new={**NEW, "occurred_at": "2026-01-01"})
    assert current(memory) == {OLD["text"], NEW["text"]}


def test_another_session_that_repeated_the_old_fact_counts_as_its_latest_time(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    add(memory, "again", "2026-03-04T20:00:00Z", Model(OLD))
    add(memory, "new", "2026-03-04T18:00:00Z", Model(NEW))
    assert current(memory) == {OLD["text"], NEW["text"]}


def test_an_owner_correction_is_not_replaced_by_a_session_from_before_it(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    memory.correct(memory.recall()[0]["id"], "The tide app runs on marlin")
    add(memory, "new", "2026-03-09T18:00:00Z", Model({**NEW, "topic": OLD["topic"], "occurred_at": "2026-03-09"}))
    assert "The tide app runs on marlin" in current(memory)


def test_later_pieces_of_one_session_can_replace_earlier_ones(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.next_piece", lambda text, start: text.index("\n") + 1 if start == 0 else len(text))
    memory.capture("claude", "long", session("2026-03-04T09:00:00Z", "a" * 30) + "\n" + session("2026-03-04T09:05:00Z", "b" * 30))

    def extract(text, candidates):
        return [dict(NEW, supersedes=candidates[0]["id"])] if candidates else [dict(OLD)]
    extract.confirm = lambda pairs: ["It moved."] * len(pairs)
    process_pending(memory, extract)
    assert current(memory) == {NEW["text"]}


def test_a_wrong_replacement_can_be_undone(memory):
    owner, agent = (memory.issue_client(role, role)["token"] for role in ("owner", "agent"))
    http = TestClient(create_app(memory, lambda text, candidates: [], worker=False))
    replace(memory)
    ids = {fact["text"]: fact["id"] for fact in memory.history()}
    url = f"/v1/facts/{ids[NEW['text']]}/undo-replacement"
    assert http.post(url, headers={"Authorization": f"Bearer {agent}"}).status_code == 403
    done = http.post(url, headers={"Authorization": f"Bearer {owner}"})
    assert done.json() == {"restored": ids[OLD["text"]]}
    assert current(memory) == {OLD["text"], NEW["text"]}
    assert memory.recall("basalt")[0]["id"] == ids[OLD["text"]]  # searchable again
    assert all(fact["replaced_because"] is None for fact in memory.history())
    assert http.post(url, headers={"Authorization": f"Bearer {owner}"}).status_code == 400


def test_a_correction_cannot_be_undone_as_a_replacement(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    with pytest.raises(ValueError):
        memory.undo_replacement(memory.correct(memory.recall()[0]["id"], "The tide app runs on marlin"))


def test_deleting_a_source_deletes_the_reason_and_restores_the_older_fact(memory):
    replace(memory)
    memory.delete_source(next(source["id"] for source in memory.sources() if source["external_id"] == "new"))
    assert current(memory) == {OLD["text"]}
    with memory.connect() as database:
        assert database.execute("SELECT COUNT(*) FROM replacements").fetchone()[0] == 0


def test_an_answer_must_name_both_facts_and_give_a_reason():
    good = {"n": 1, "old": "tide app on basalt", "new": "tide app on juniper", "why": "It moved.", "replaces": True}
    assert read_answers({"answers": [good]}, 1) == ["Old: tide app on basalt. New: tide app on juniper. It moved."]
    for change in ({"old": ""}, {"new": None}, {"why": " "}, {"replaces": False}, {"replaces": "true"}, {"n": 2}, {"n": "1"}):
        assert read_answers({"answers": [{**good, **change}]}, 1) == [None]
    assert read_answers({"answers": [good, {**good, "replaces": False}]}, 1) == [None]
    assert read_answers({"answers": [good]}, 2) == ["Old: tide app on basalt. New: tide app on juniper. It moved.", None]


def test_the_check_sends_only_the_two_facts(monkeypatch):
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answers": []}'}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    assert Extractor("https://provider.example/v1", "key", "model").confirm([("old text", "new text")]) == [None]
    pairs = json.JSONDecoder().raw_decode(sent[0]["json"]["messages"][1]["content"])[0]
    assert pairs == {"pairs": [{"n": 1, "old_fact": "old text", "new_fact": "new text"}]}
    assert sent[0]["timeout"] == 60


def test_times_come_from_message_headers():
    text = session("2026-03-04T09:00:00Z") + "\n" + session("2026-03-04T10:00:00Z", "see [2027-01-01T00:00:00Z] in the log")
    first, last = session_times(text)
    assert (first.hour, last.hour, last.year) == (9, 10, 2026)
    assert session_times(text, text.index("see"))[0].hour == 10  # inside the second message
    assert session_times("user: hello") is None and session_times("[2026-99-99T00:00:00Z] user: hello") is None
    assert happened_order("2026-03-04T18:00:00Z", "2026-03-04") == 0
    assert happened_order("2026-03-05", None) is None
    assert is_later(1, None, same_topic=True) and not is_later(1, None, same_topic=False)


def test_the_console_shows_the_reason_and_undoes_a_replacement(memory):
    token = memory.issue_client("owner", "owner")["token"]
    replace(memory)
    with chromium() as browser, serve(memory) as origin:
        device = Device(browser, "desktop")
        page = device.page
        page.goto(origin)
        page.evaluate("token => passkeys.post('/v1/session', { token })", token)
        page.goto(f"{origin}/#/history")
        page.reload()
        page.locator(".row", has_text=NEW["text"]).click()
        page.get_by_text("It moved.").wait_for()
        page.get_by_role("button", name="Both are true: undo").click()
        page.get_by_text("Both facts are current again.").wait_for()
        assert not device.errors
    assert current(memory) == {OLD["text"], NEW["text"]}
