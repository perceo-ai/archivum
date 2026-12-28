import hashlib
import json
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

from archivum_v2.api import process_pending
from archivum_v2.memory import Memory

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import recheck_replacements as recheck  # noqa: E402

LATER = "2100-01-01T00:00:00+00:00"


class Proposes:
    """Stores one fact for each text and lets it replace the first one it was shown."""

    def __init__(self, text, topic, day):
        self.fact = {"text": text, "topic": topic, "occurred_at": day}

    def __call__(self, text, candidates):
        old = next((fact["id"] for fact in candidates if fact["topic"] == self.fact["topic"]), None)
        return [{**self.fact, "supersedes": old}]

    def confirm(self, pairs):
        return ["It moved." for _ in pairs]


class Answers:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def confirm(self, pairs):
        self.asked.append(pairs)
        return [self.answer(pair) for pair in pairs]


class Clock:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def say(memory, name, hour, text, topic, day="2026-03-04"):
    memory.capture("claude", name, f"[2026-03-04T{hour:02}:00:00Z] user: hello")
    process_pending(memory, Proposes(text, topic, day))


@pytest.fixture
def memory(tmp_path):
    """Six things that each moved once, so six replacements."""
    memory = Memory(tmp_path / "brain.sqlite")
    for n in range(6):
        say(memory, f"old{n}", 9, f"Boat {n} is moored at the elm pier", f"project:boat{n}:pier")
        say(memory, f"new{n}", 18, f"Boat {n} is moored at the oak pier", f"project:boat{n}:pier")
    return memory


@pytest.fixture
def listed(memory, tmp_path):
    path = tmp_path / "list.jsonl"
    recheck.write_list(memory.path, path, LATER)
    return path


def ask(memory, listed, model, clock=None, **options):
    clock = clock or Clock()
    return recheck.ask(memory.path, listed, listed.with_name("answers.jsonl"), model, clock=clock, sleep=clock.sleep, **options)


def counts(listed):
    return recheck.counts(listed, listed.with_name("answers.jsonl"))


def content(path):
    with sqlite3.connect(path) as database:
        return hashlib.sha256("\n".join(database.iterdump()).encode()).hexdigest()


def test_the_list_holds_every_replacement_as_ids_only(memory, listed):
    rows = [json.loads(line) for line in listed.read_text().splitlines()]
    links = {(fact["id"], fact["supersedes"]) for fact in memory.history() if fact["supersedes"]}
    assert len(links) == 6 and {(row["fact_id"], row["old_id"]) for row in rows} == links
    assert all(set(row) == {"fact_id", "old_id", "checked", "undated"} for row in rows)
    assert "pier" not in listed.read_text()
    assert stat.S_IMODE(listed.stat().st_mode) == 0o600


def test_the_list_is_never_overwritten(memory, listed):
    with pytest.raises(FileExistsError):
        recheck.write_list(memory.path, listed, LATER)


def test_replacements_made_after_the_given_time_are_not_listed(memory, tmp_path):
    with memory.connect() as database:
        database.execute("UPDATE replacements SET replaced_at = '2099-01-01T00:00:00+00:00' WHERE rowid = 1")
    assert recheck.write_list(memory.path, tmp_path / "some.jsonl", "2098-01-01T00:00:00+00:00") == 5


def test_corrections_and_company_facts_and_copies_are_not_listed(memory, tmp_path):
    corrected = next(fact for fact in memory.recall(limit=20) if "Boat 0" in fact["text"])
    memory.correct(corrected["id"], "Boat 0 is moored at the ash pier")
    with memory.connect() as database:
        database.execute("UPDATE facts SET scope_id = 'company' WHERE text LIKE 'Boat 1 %'")
        database.execute("UPDATE facts SET text = 'Boat 2 is moored at the ELM pier' WHERE text = 'Boat 2 is moored at the oak pier'")
    # Boat 0's own first replacement stays in; the owner's correction, Boat 1 and Boat 2 do not.
    assert recheck.write_list(memory.path, tmp_path / "some.jsonl", LATER) == 4


def test_a_replacement_without_a_recorded_check_or_a_date_is_marked(memory, tmp_path):
    with memory.connect() as database:
        database.execute("DELETE FROM replacements WHERE rowid = 1")
        database.execute("UPDATE facts SET occurred_at = NULL WHERE text = 'Boat 3 is moored at the oak pier'")
    path = tmp_path / "some.jsonl"
    recheck.write_list(memory.path, path, LATER)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert sorted((row["checked"], row["undated"]) for row in rows) == [(False, False), (True, False), (True, False), (True, False), (True, False), (True, True)]


def test_each_pair_is_asked_once_in_groups_of_four_and_only_counted(memory, listed):
    before, model = content(memory.path), Answers(lambda pair: "Same boat." if "Boat 1" in pair["old"] else "" if "Boat 2" in pair["old"] else None)
    assert ask(memory, listed, model) == "every pair was asked"
    assert [len(group) for group in model.asked] == [4, 2]
    assert sorted(model.asked[0][0]) == ["new", "new_date", "old", "old_date"]
    assert {(pair["old"], pair["new"], pair["old_date"], pair["new_date"]) for group in model.asked for pair in group} == {
        (f"Boat {n} is moored at the elm pier", f"Boat {n} is moored at the oak pier", "2026-03-04", "2026-03-04") for n in range(6)}
    assert counts(listed)["all"] == {"listed": 6, "still a replacement": 1, "doubtful": 1, "not answered": 4, "not asked": 0, "changed since": 0}
    assert content(memory.path) == before
    answers = listed.with_name("answers.jsonl")
    assert "pier" not in answers.read_text() and "boat" not in answers.read_text().lower()
    assert stat.S_IMODE(answers.stat().st_mode) == 0o600


def test_the_database_is_opened_for_reading_only(memory):
    with recheck.reading(memory.path) as database, pytest.raises(sqlite3.OperationalError, match="readonly"):
        database.execute("DELETE FROM facts")


def test_a_second_run_asks_only_what_has_no_answer(memory, listed):
    ask(memory, listed, Answers(lambda pair: None if "Boat 5" in pair["old"] else ""))
    again = Answers(lambda pair: "Same boat.")
    ask(memory, listed, again)
    assert [[pair["old"] for pair in group] for group in again.asked] == [["Boat 5 is moored at the elm pier"]]
    assert counts(listed)["all"]["doubtful"] == 5 and counts(listed)["all"]["still a replacement"] == 1


def test_a_replacement_undone_meanwhile_is_not_asked(memory, listed):
    memory.undo_replacement(json.loads(listed.read_text().splitlines()[0])["fact_id"])
    model = Answers(lambda pair: "")
    ask(memory, listed, model)
    assert sum(map(len, model.asked)) == 5 and counts(listed)["all"]["changed since"] == 1


def test_it_uses_at_most_a_tenth_of_the_time(memory, listed):
    clock = Clock()

    def slow(pair):
        clock.now += 2
        return ""
    ask(memory, listed, Answers(slow), clock)
    assert sum(clock.slept) == 9 * 8  # after the group of four; nothing follows the last one


def test_it_stops_when_more_texts_wait_than_at_the_start(memory, listed):
    def arrives(pair):
        memory.capture("claude", f"waiting {pair['old']}", "[2026-03-05T09:00:00.000Z] user: hello")
        return ""
    model = Answers(arrives)
    assert ask(memory, listed, model, more_waiting=3) == "stopped: 4 more texts wait than at the start"
    assert len(model.asked) == 1 and counts(listed)["all"]["not asked"] == 2


def test_it_stops_after_three_failed_requests(memory, listed):
    class Down(Answers):
        def confirm(self, pairs):
            self.asked.append(pairs)
            raise TimeoutError
    model = Down(None)
    assert ask(memory, listed, model, group=1) == "stopped: 3 requests failed in a row"
    assert len(model.asked) == 3 and counts(listed)["all"]["not answered"] == 3
