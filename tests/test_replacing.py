import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from browser import Device, chromium, serve
from archivum_v2.api import create_app, process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.memory import Memory
from archivum_v2.replacing import CHECK_PROMPT, LOST_PROMPT, happened_order, is_later, may_be_past, read_answers, read_lost, session_times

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
    memory.capture("claude", name, session(at, model.fact["text"]))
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
    assert [[(pair["old"], pair["new"]) for pair in pairs] for pairs in model.asked] == [[(OLD["text"], NEW["text"])]]
    kept = {fact["text"]: fact for fact in memory.history()}
    assert kept[NEW["text"]]["supersedes"] == kept[OLD["text"]]["id"]
    assert kept[NEW["text"]]["replaced_because"] == "It moved."


@pytest.mark.parametrize("old_at, new_at", [
    ("2026-03-04T09:00:00Z", "2026-03-04T09:00:00Z"),  # the same time
    (None, "2026-03-04T18:00:00Z"),
    ("2026-03-04T09:00:00Z", None),
])
def test_without_a_clearly_later_session_time_both_facts_stay_and_no_request_is_made(memory, old_at, new_at):
    model = replace(memory, old_at, new_at)
    assert current(memory) == {OLD["text"], NEW["text"]}
    assert model.asked == []


def test_an_older_session_that_arrived_later_is_asked_about_the_other_way_round(memory):
    model = replace(memory, "2026-03-04T18:00:00Z", "2026-03-04T09:00:00Z")
    assert [(pair["old"], pair["new"]) for pair in model.asked[0]] == [(NEW["text"], OLD["text"])] and len(model.asked) == 1
    assert current(memory) == {OLD["text"]}  # said in the evening, so what the morning said is out of date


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
    model = add(memory, "new", "2026-03-04T18:00:00Z", Model(NEW))
    assert [[(pair["old"], pair["new"]) for pair in pairs] for pairs in model.asked] == [[(NEW["text"], OLD["text"])]]
    assert current(memory) == {OLD["text"]}


def test_an_owner_correction_is_not_replaced_by_a_session_from_before_it(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    memory.correct(memory.recall()[0]["id"], "The tide app runs on marlin")
    add(memory, "new", "2026-03-09T18:00:00Z", Model({**NEW, "topic": OLD["topic"], "occurred_at": "2026-03-09"}))
    assert "The tide app runs on marlin" in current(memory)


def test_later_pieces_of_one_session_can_replace_earlier_ones(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.next_piece", lambda text, start, limit: text.index("\n") + 1 if start == 0 else len(text))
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
    good = {"n": 1, "old": "tide app on basalt", "new": "tide app on juniper", "lost": [], "why": "It moved.", "replaces": True}
    assert read_answers({"answers": [good]}, 1) == ["Old: tide app on basalt. New: tide app on juniper. It moved."]
    for change in ({"old": ""}, {"new": None}, {"why": " "}, {"lost": None}, {"lost": ""}, {"replaces": "true"}, {"n": 2}, {"n": "1"}):
        assert read_answers({"answers": [{**good, **change}]}, 1) == [None]  # no readable answer
    for change in ({"lost": ["at most 2 GB each"]}, {"lost": [""]}, {"replaces": False}, {"replaces": False, "lost": None, "old": 5}):
        assert read_answers({"answers": [{**good, **change}]}, 1) == [""]  # both facts stay
    assert read_answers({"answers": [good, {**good, "replaces": False}]}, 1) == [None]
    assert read_answers({"answers": [{name: value for name, value in good.items() if name != "lost"}]}, 1) == [None]
    assert read_answers({"answers": [good]}, 2) == ["Old: tide app on basalt. New: tide app on juniper. It moved.", None]


def test_a_name_in_parts_is_read_as_text():
    parts = {"n": 1, "old": {"subject": "Tide app", "property": "runs on basalt"}, "new": "tide app on juniper", "lost": [], "why": "It moved.", "replaces": True}
    assert read_answers({"answers": [parts]}, 1) == ["Old: Tide app: runs on basalt. New: tide app on juniper. It moved."]
    for unclear in ({}, {"subject": ""}, {"subject": "Tide app", "port": 8600}, ["Tide app"]):
        assert read_answers({"answers": [{**parts, "old": unclear}]}, 1) == [None]


@pytest.mark.parametrize("fence", ["{}", "```json\n{}\n```", "Here it is: {}"])
def test_an_answer_that_gives_a_name_twice_is_not_read(monkeypatch, fence):
    first = '{"n": 1, "old": "a", "new": "b", "lost": ["at most 2 GB each"], "lost": [], "why": "It moved.", "replaces": true}'
    second = '{"n": 2, "old": "c", "new": "d", "lost": [], "why": "It moved.", "replaces": true}'
    content = fence.replace("{}", '{"answers": [' + first + ", " + second + "]}")
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: httpx.Response(200, json={"choices": [{"message": {"content": content}}]}, request=httpx.Request("POST", url)))
    pair = {"old": "a", "old_date": None, "new": "b", "new_date": None}
    assert Extractor("https://provider.example/v1", "test", "model").approved([pair, pair]) == [None, "Old: c. New: d. It moved."]


def test_many_replacements_are_asked_in_small_requests_and_a_failure_keeps_only_its_own(memory):
    olds = [{**OLD, "text": f"Boat {n} lies at pier {n}", "topic": f"project:boat-{n}:pier"} for n in range(11)]
    news = [{**NEW, "text": f"Boat {n} lies at the new quay", "topic": f"project:boat-{n}:quay"} for n in range(11)]

    class Many(Model):
        def __call__(self, text, candidates):
            known = {fact["text"]: fact["id"] for fact in candidates}
            return [{**new, "supersedes": known[old["text"]]} for old, new in zip(olds, news)]

        def confirm(self, pairs):
            self.asked.append(len(pairs))
            if len(self.asked) == 2:
                raise httpx.ReadTimeout("slow")
            return ["It moved."] * len(pairs)
    memory.apply(memory.capture("claude", "old", session("2026-03-04T09:00:00Z")), olds)
    model = add(memory, "new", "2026-03-04T18:00:00Z", Many(NEW))
    assert model.asked == [4, 4, 2]  # ten at most; the eleventh keeps both facts
    left = {fact["text"] for fact in memory.recall(limit=50)} & {old["text"] for old in olds}
    assert left == {olds[n]["text"] for n in (4, 5, 6, 7, 10)}
    with memory.connect() as database:
        assert [tuple(row) for row in database.execute("SELECT pairs, approved, error FROM replacement_checks")] == [(4, 4, None), (4, 0, "ReadTimeout"), (2, 2, None)]


def test_the_check_sends_only_the_two_facts(monkeypatch):
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answers": []}'}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    assert Extractor("https://provider.example/v1", "key", "model").confirm([{"old": "old text", "old_date": "2026-03-04", "new": "new text", "new_date": None}]) == [None]
    pairs = json.JSONDecoder().raw_decode(sent[0]["json"]["messages"][1]["content"])[0]
    assert pairs == {"pairs": [{"n": 1, "old_fact": "old text", "old_date": "2026-03-04", "new_fact": "new text", "new_date": None}]}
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


def stored(memory):
    """Every fact's text with whether it is current, oldest first."""
    everything = memory.history()[::-1]
    replaced = {fact["supersedes"] for fact in everything}
    return [(fact["text"], fact["id"] not in replaced) for fact in everything]


def undo(memory):
    memory.undo_replacement(next(fact["id"] for fact in memory.history() if fact["text"] == NEW["text"]))


REWORDED = {**NEW, "text": "Juniper is where the tide app runs"}


@pytest.mark.parametrize("fact, at", [
    ({**NEW, "occurred_at": "2026-03-09"}, "2026-03-09T10:00:00Z"),
    (REWORDED, "2026-03-04T20:00:00Z"),
    ({**REWORDED, "topic": OLD["topic"], "occurred_at": "2026-03-09"}, "2026-03-09T10:00:00Z"),
])
def test_a_fact_the_owner_restored_is_never_replaced_automatically_again(memory, fact, at):
    replace(memory)
    undo(memory)
    model = add(memory, "again", at, Proposes(fact, OLD["text"]))
    assert OLD["text"] in current(memory) and fact["text"] in current(memory)
    assert model.asked == []


def test_a_restored_fact_stays_protected_when_restated_and_after_the_other_source_is_deleted(memory):
    replace(memory)
    undo(memory)
    memory.delete_source(next(source["id"] for source in memory.sources() if source["external_id"] == "new"))
    add(memory, "restated", "2026-03-06T10:00:00Z", Proposes({**OLD, "occurred_at": "2026-03-06"}, None))
    add(memory, "again", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, OLD["text"]))
    assert current(memory) == {OLD["text"], NEW["text"]}


class Proposes(Model):
    """Proposes to replace the fact with this text, if it is shown."""

    def __init__(self, fact, old, approve=True):
        super().__init__(fact, approve)
        self.old = old

    def __call__(self, text, candidates):
        return [{**self.fact, "supersedes": next((c["id"] for c in candidates if c["text"] == self.old), None)}]


def test_a_correction_is_not_replaced_by_a_text_without_a_time(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    memory.correct(memory.recall()[0]["id"], "The tide app runs on marlin")
    add(memory, "note", None, Model({**NEW, "topic": OLD["topic"], "occurred_at": "2027-06-01"}))
    assert current(memory) == {"The tide app runs on marlin", NEW["text"]}


def test_a_correction_repeated_by_an_undated_note_still_counts_from_when_it_was_made(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    memory.correct(memory.recall()[0]["id"], "The tide app runs on marlin")
    add(memory, "note", None, Proposes({**OLD, "text": "The tide app runs on marlin"}, None))
    add(memory, "new", "2026-03-09T18:00:00Z", Model({**NEW, "topic": OLD["topic"], "occurred_at": "2026-03-09"}))
    assert "The tide app runs on marlin" in current(memory)


@pytest.mark.parametrize("day", ["2026-03-04", "2026-03-09"])
def test_an_approved_replacement_links_a_new_fact_that_is_already_stored(memory, day):
    add(memory, "old", "2026-03-04T09:00:00Z", Proposes(OLD, None))
    add(memory, "unlinked", "2026-03-04T10:00:00Z", Proposes(NEW, None))
    add(memory, "linked", f"{day}T18:00:00Z", Proposes({**NEW, "occurred_at": day}, OLD["text"]))
    assert [text for text, is_current in stored(memory) if is_current] == [NEW["text"]]
    kept = next(fact for fact in memory.history() if fact["replaced_because"])
    assert kept["replaced_because"] == "It moved."
    memory.undo_replacement(kept["id"])
    assert sorted(text for text, is_current in stored(memory) if is_current) == sorted([OLD["text"], NEW["text"]])


def test_a_stored_fact_that_already_replaced_another_keeps_the_second_one(memory):
    other = {**OLD, "text": "The tide app is hosted by Quillcloud", "topic": "service:quillcloud:tide-app"}
    add(memory, "old", "2026-03-04T09:00:00Z", Proposes(OLD, None))
    add(memory, "other", "2026-03-04T09:30:00Z", Proposes(other, None))
    add(memory, "new", "2026-03-04T10:00:00Z", Proposes(NEW, OLD["text"]))
    add(memory, "again", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, other["text"]))
    assert sorted(text for text, is_current in stored(memory) if is_current) == sorted([other["text"], NEW["text"]])


def test_restating_a_fact_needs_no_question(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Model(OLD))
    assert add(memory, "again", "2026-03-09T09:00:00Z", Model({**OLD, "occurred_at": "2026-03-09"})).asked == []
    assert current(memory) == {OLD["text"]}


def test_the_question_covers_facts_that_say_two_things_and_gives_the_dates(memory):
    assert "says something else" in CHECK_PROMPT and "plan" in CHECK_PROMPT
    now = {"text": "The tide app now runs on juniper", "topic": NEW["topic"], "occurred_at": None}
    model = replace(memory, new=now)
    assert model.asked == [[{"old": OLD["text"], "old_date": "2026-03-04", "new": now["text"], "new_date": None}]]
    assert current(memory) == {now["text"]}


@pytest.mark.parametrize("topic", [NEW["topic"], OLD["topic"]])
def test_a_fact_without_a_date_that_may_be_about_the_past_never_replaces_and_is_not_asked_about(memory, topic):
    assert replace(memory, new={**NEW, "topic": topic, "occurred_at": None}).asked == []
    assert current(memory) == {OLD["text"], NEW["text"]}


@pytest.mark.parametrize("text, date, past", [
    ("The tide app runs on juniper", None, True),
    ("The tide app runs on juniper", "2026-03-04", False),
    ("The tide app no longer runs on basalt", None, False),
    ("Now the tide app runs on juniper", None, False),
    ("The tide app ran on juniper until now", None, True),
    ("The tide app is known to run on juniper", None, True),
    ("The tide app runs on juniper", "some day", True),
])
def test_which_facts_may_be_about_the_past(text, date, past):
    assert may_be_past(text, date) is past


def test_each_question_is_counted_without_its_content(memory):
    replace(memory)
    replace_failed = Proposes({**OLD, "text": "The tide app runs on marlin", "occurred_at": "2026-03-09"}, NEW["text"], approve=httpx.ReadTimeout("slow"))
    add(memory, "later", "2026-03-09T10:00:00Z", replace_failed)
    with memory.connect() as database:
        rows = [tuple(row) for row in database.execute("SELECT pairs, approved, error FROM replacement_checks ORDER BY rowid")]
        assert all(row[0] >= 0 for row in database.execute("SELECT seconds FROM replacement_checks"))
    assert rows == [(1, 1, None), (1, 0, "ReadTimeout")]


def test_a_failed_duration_record_does_not_lose_the_extraction(memory, monkeypatch, caplog):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(memory, "count_check", locked)
    replace(memory)
    assert current(memory) == {NEW["text"]}  # stored and replaced, from the first and only extraction
    assert "replacement check not recorded: OperationalError" in caplog.text


def test_the_question_asks_for_a_verdict_in_every_answer_and_one_without_it_is_not_read():
    assert "ends with replaces, also when it is false" in CHECK_PROMPT
    answer = {"n": 1, "old": "The tide app on basalt", "new": "The tide app on juniper", "lost": [], "why": "It moved."}
    assert read_answers({"answers": [answer]}, 1) == [None]
    assert read_answers({"answers": [{**answer, "replaces": False}]}, 1) == [""]


def test_a_restored_fact_stays_protected_when_only_its_newer_copy_is_left(memory):
    replace(memory)
    undo(memory)
    add(memory, "restated", "2026-03-06T10:00:00Z", Proposes({**OLD, "occurred_at": "2026-03-06"}, None))
    memory.delete_source(next(source["id"] for source in memory.sources() if source["external_id"] == "old"))
    model = add(memory, "again", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, OLD["text"]))
    assert current(memory) == {OLD["text"], NEW["text"]} and model.asked == []


def test_an_undo_does_not_show_a_statement_twice(memory):
    replace(memory)
    add(memory, "unclear", None, Proposes({**OLD, "occurred_at": None}, None))  # both are current already
    assert sorted(text for text, is_current in stored(memory) if is_current) == sorted([OLD["text"], NEW["text"]])
    undo(memory)
    assert sorted(text for text, is_current in stored(memory) if is_current) == sorted([OLD["text"], NEW["text"]])
    model = add(memory, "again", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, OLD["text"]))
    assert OLD["text"] in current(memory) and model.asked == []


def test_deleting_the_session_that_led_to_a_link_removes_the_link(memory):
    add(memory, "old", "2026-03-04T09:00:00Z", Proposes(OLD, None))
    add(memory, "unlinked", "2026-03-04T10:00:00Z", Proposes(NEW, None))
    add(memory, "linked", "2026-03-04T18:00:00Z", Proposes(NEW, OLD["text"]))
    assert current(memory) == {NEW["text"]}
    memory.delete_source(next(source["id"] for source in memory.sources() if source["external_id"] == "linked"))
    assert current(memory) == {OLD["text"], NEW["text"]}
    assert memory.recall("basalt")[0]["text"] == OLD["text"]  # searchable again


def delete(memory, name):
    memory.delete_source(next(source["id"] for source in memory.sources() if source["external_id"] == name))


def shown(memory):
    return sorted(text for text, is_current in stored(memory) if is_current)


def test_an_earlier_version_can_still_write_replacements(memory):
    with memory.connect() as database:  # it names no columns, so a fifth one would fail every extraction
        assert [row["name"] for row in database.execute("PRAGMA table_info(replacements)")] == ["fact_id", "old_id", "reason", "replaced_at"]


def test_deleting_the_session_takes_its_replacement_back_from_a_newer_copy(memory):
    replace(memory)
    add(memory, "repeated", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, None))
    assert shown(memory) == [NEW["text"]]
    delete(memory, "new")
    assert shown(memory) == sorted([OLD["text"], NEW["text"]])


def test_deleting_a_session_in_the_middle_keeps_the_first_fact_replaced(memory):
    newest = {**OLD, "text": "The tide app runs on marlin", "occurred_at": "2026-03-12"}
    replace(memory)
    add(memory, "repeated", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, None))
    add(memory, "newest", "2026-03-12T10:00:00Z", Proposes(newest, NEW["text"]))
    delete(memory, "new")
    assert shown(memory) == [newest["text"]]


def test_a_restored_fact_stays_protected_when_only_its_older_copy_is_left(memory):
    add(memory, "older", "2026-03-02T09:00:00Z", Proposes({**OLD, "occurred_at": "2026-03-02"}, None))
    replace(memory)
    undo(memory)
    delete(memory, "old")
    model = add(memory, "again", "2026-03-09T10:00:00Z", Proposes({**NEW, "occurred_at": "2026-03-09"}, OLD["text"]))
    assert shown(memory) == sorted([OLD["text"], NEW["text"]]) and model.asked == []


def test_an_undo_shows_a_statement_once_when_its_copy_replaced_something_itself(memory):
    other = {**OLD, "text": "The tide app is hosted by Quillcloud", "topic": "service:quillcloud:tide-app", "occurred_at": "2026-03-05"}
    replace(memory)
    add(memory, "other", "2026-03-05T10:00:00Z", Proposes(other, None))
    add(memory, "back", "2026-03-06T10:00:00Z", Proposes({**OLD, "occurred_at": "2026-03-06"}, other["text"]))
    assert shown(memory) == sorted([OLD["text"], NEW["text"]])
    memory.undo_replacement(next(fact["id"] for fact in memory.history() if fact["text"] == NEW["text"]))
    assert shown(memory) == sorted([OLD["text"], NEW["text"]])


def answered(monkeypatch, content, finish="stop", tokens=42):
    sent = []
    def post(url, **kwargs):
        sent.append(kwargs["json"])
        reply = {"choices": [{"finish_reason": finish, "message": {"content": content}}], "usage": {"completion_tokens": tokens}}
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    return sent


PAIR = {"old": "The tide app runs on basalt", "old_date": "2026-03-04", "new": "The tide app runs on juniper", "new_date": "2026-03-05"}
YES = {"n": 1, "old": "a", "new": "b", "lost": [], "why": "It moved.", "replaces": True}


def test_the_model_server_gets_the_exact_format_and_a_length_limit(monkeypatch):
    sent = answered(monkeypatch, json.dumps({"answers": [YES, {**YES, "n": 2}]}))
    assert Extractor("https://provider.example/v1", "key", "model", {"max_tokens": 9}).approved([PAIR, PAIR]) == ["Old: a. New: b. It moved."] * 2
    schema = sent[0]["response_format"]["json_schema"]["schema"]["properties"]["answers"]
    assert schema["minItems"] == schema["maxItems"] == 2 and schema["items"]["required"] == list(YES)
    assert sent[0]["max_tokens"] == 1000


def test_an_answer_that_was_cut_off_is_no_answer_even_if_it_can_be_read(monkeypatch):
    answered(monkeypatch, json.dumps({"answers": [YES]}), finish="length")
    with pytest.raises(ValueError, match="cut off"):
        Extractor("https://provider.example/v1", "key", "model").confirm([PAIR])


def test_a_cut_off_answer_keeps_both_facts_and_is_counted_as_failed(memory, monkeypatch):
    answered(monkeypatch, json.dumps({"answers": [YES]}), finish="length")
    model = Proposes(NEW, OLD["text"])
    model.confirm = Extractor("https://provider.example/v1", "key", "model").confirm
    add(memory, "old", "2026-03-04T09:00:00Z", Proposes(OLD, None))
    add(memory, "new", "2026-03-04T10:00:00Z", model)
    assert current(memory) == {OLD["text"], NEW["text"]}
    with memory.connect() as database:
        assert [tuple(row) for row in database.execute("SELECT approved, error FROM replacement_checks")] == [(0, "ValueError")]


def test_each_request_logs_its_size_but_not_its_content(monkeypatch, caplog):
    caplog.set_level("INFO", logger="archivum")
    extractor = Extractor("https://provider.example/v1", "key", "model")
    answered(monkeypatch, json.dumps({"answers": [YES]}))
    extractor.approved([PAIR])
    answered(monkeypatch, "{", finish="length", tokens=550)
    with pytest.raises(ValueError):
        extractor.confirm([PAIR])
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    with pytest.raises(httpx.ReadTimeout):
        extractor.confirm([PAIR])
    assert [line.split(" s, ")[1] for line in caplog.messages] == ["42 tokens, cut off: no", "550 tokens, cut off: yes", "unknown tokens, cut off: unknown"]
    assert "tide" not in caplog.text and "moved" not in caplog.text


BOAT = {"old": "The boat lies at pier 4, and nobody may sail alone.", "old_date": None, "new": "The boat lies at pier 9.", "new_date": None}


def part(status, quote="nobody may sail alone"):
    return {"quote": quote, "why": "It is about sailing.", "status": status}


@pytest.mark.parametrize("parts, lost", [
    ([], []), ([part("mentioned"), part("ended")], []),
    ([part("ended", "pier 4"), part("still true")], ["nobody may sail alone"]),
    ([part("still true", "Nobody may sail ALONE.")], ["Nobody may sail ALONE."]),
    ([part("still true", "the engine is checked in May")], None),  # the old fact does not say that
    ([part("still true", "")], None), ([part("still true", None)], None), ([part("maybe")], None), (["still true"], None), (None, None), ("", None),
])
def test_only_words_of_the_old_fact_that_are_still_true_stop_a_replacement(parts, lost):
    assert read_lost({"answers": [{"n": 1, "parts": parts}]}, [BOAT]) == [lost]


def test_a_missing_or_doubled_second_answer_is_no_answer():
    good = {"n": 1, "parts": []}
    assert read_lost({"answers": [good, {"n": 1, "parts": [part("still true")]}]}, [BOAT]) == [None]
    assert read_lost({"answers": [{"n": 2, "parts": []}]}, [BOAT, BOAT]) == [None, []]
    assert read_lost({"answers": [{"n": 1}]}, [BOAT]) == [None]


class TwoQuestions:
    """A model server that approves the old facts in `yes` and then finds in them what `lost` says: [] is nothing,
    None is no answer. Without `lost` the second request times out."""

    def __init__(self, monkeypatch, yes, lost, finish="stop"):
        self.yes, self.lost, self.finish, self.asked = yes, lost, finish, []
        monkeypatch.setattr(httpx, "post", self.post)

    def post(self, url, **kwargs):
        system, user = (message["content"] for message in kwargs["json"]["messages"])
        olds, again = [pair["old_fact"] for pair in json.JSONDecoder().raw_decode(user)[0]["pairs"]], system == LOST_PROMPT
        self.asked.append((again, olds))
        if again and self.lost is None:
            raise httpx.ReadTimeout("slow")
        answers = [{"n": n, "parts": [part("still true", quote) for quote in self.lost[old]]} if again else {**YES, "n": n, "old": old, "replaces": old in self.yes}
                   for n, old in enumerate(olds, start=1) if not again or self.lost[old] is not None]
        choice = {"finish_reason": self.finish if again else "stop", "message": {"content": json.dumps({"answers": answers})}}
        return httpx.Response(200, json={"choices": [choice]}, request=httpx.Request("POST", url))


def ask(names):
    return Extractor("https://provider.example/v1", "key", "model").confirm([{**PAIR, "old": name} for name in names])


def test_only_approved_pairs_are_asked_again_and_each_answer_reaches_its_own_pair(monkeypatch):
    server = TwoQuestions(monkeypatch, "acd", {"a": ["a"], "c": [], "d": None})
    assert ask("abcd") == ["", "", "Old: c. New: b. It moved.", None]
    assert server.asked == [(False, ["a", "b", "c", "d"]), (True, ["a", "c", "d"])]


def test_nothing_is_asked_again_without_an_approval(monkeypatch):
    server = TwoQuestions(monkeypatch, "", None)
    assert ask("ab") == ["", ""] and len(server.asked) == 1


@pytest.mark.parametrize("lost, finish, left, approved, error", [
    ([], "stop", {NEW["text"]}, 1, None),
    ([OLD["text"]], "stop", {OLD["text"], NEW["text"]}, 0, None),
    ([], "length", {OLD["text"], NEW["text"]}, 0, "ValueError"),  # cut off
    (None, "stop", {OLD["text"], NEW["text"]}, 0, "ReadTimeout"),
])
def test_a_fact_is_replaced_only_when_the_second_answer_names_nothing(memory, monkeypatch, lost, finish, left, approved, error):
    TwoQuestions(monkeypatch, [OLD["text"]], None if lost is None else {OLD["text"]: lost}, finish)
    model = Proposes(NEW, OLD["text"])
    model.confirm = Extractor("https://provider.example/v1", "key", "model").confirm
    add(memory, "old", "2026-03-04T09:00:00Z", Proposes(OLD, None))
    add(memory, "new", "2026-03-04T10:00:00Z", model)
    assert current(memory) == left  # the new fact is stored in every case
    with memory.connect() as database:
        assert [tuple(row) for row in database.execute("SELECT approved, error FROM replacement_checks")] == [(approved, error)]


def test_the_question_says_that_details_of_a_passed_state_are_not_lost():
    allowed, kept = CHECK_PROMPT.split("Neither does what only described a state that has passed", 1)[1].split("does belong there", 1)
    assert "how long it had waited" in allowed and "earlier or expected numbers" in allowed
    for still_true in ("rule", "limit", "condition", "deadline", "permission"):
        assert still_true in allowed.rsplit(".", 1)[1]
    assert "still waiting or open" in kept


def test_the_question_tells_a_number_left_from_a_number_done():
    assert "how many are waiting, missing or left" in CHECK_PROMPT and "does not say how many are left" in CHECK_PROMPT
    assert "of the very same things" in CHECK_PROMPT and "A number of other things replaces nothing" in CHECK_PROMPT
    assert "waiting" not in LOST_PROMPT  # the second question stays as it was
