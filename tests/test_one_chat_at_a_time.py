"""A chat's waiting texts are read one after the other, with the same growing list of known facts in front of each."""
from test_automatic import automatic
from test_typed_first import TASK, read, session, source

import pytest

from archivum_v2 import known_facts
from archivum_v2.api import process_pending
from archivum_v2.known_facts import KnownFacts
from archivum_v2.memory import Memory
from archivum_v2.records import Records
from archivum_v2.transcripts import Transcripts


def chat(name, hours, session_id, **options):
    return source(name, hours=hours, session_id=session_id, **options)


def test_texts_of_one_chat_follow_each_other():
    waiting = [chat("a1", 1.9, "a"), chat("b1", 1.8, "b"), chat("a2", 1.7, "a"), chat("b2", 1.6, "b"), chat("a3", 1.5, "a")]
    assert read(waiting, 5) == ["a1", "a2", "a3", "b1", "b2"]


def test_a_big_chat_goes_ahead_at_most_five_texts_at_a_time():
    waiting = [chat("a0", 1.9, "a"), chat("b0", 1.8, "b"), chat("c0", 1.7, "c")] + [chat(f"a{n}", 1.6 - n / 100, "a") for n in range(1, 12)]
    assert read(waiting, 14) == ["a0", "a1", "a2", "a3", "a4", "b0", "c0", "a5", "a6", "a7", "a8", "a9", "a10", "a11"]


def test_a_chat_with_the_oldest_texts_does_not_start_another_five_ahead_of_others():
    waiting = [chat(f"a{n}", 1.9 - n / 100, "a") for n in range(6)] + [chat("b0", 1.8, "b")] + [chat(f"a{n}", 1.7 - n / 100, "a") for n in range(6, 9)]
    assert read(waiting, 10) == ["a0", "a1", "a2", "a3", "a4", "a5", "b0", "a6", "a7", "a8"]


def test_texts_without_a_chat_stay_in_the_order_they_arrived():
    waiting = [source("n1", hours=1.9), chat("a1", 1.8, "a"), source("n2", hours=1.7), chat("a2", 1.6, "a")]
    assert read(waiting, 4) == ["n1", "a1", "a2", "n2"]


def test_typed_texts_and_the_share_of_the_others_come_before_staying_with_a_chat():
    waiting = [chat(f"t{n}", 1 - n / 100, "t") for n in range(4)] + [chat(f"a{n}", 3 - n / 100, "t", kind="agent") for n in range(2)]
    assert read(waiting, 6) == ["t0", "t1", "a0", "t2", "t3", "a1"]


def test_a_long_text_still_goes_on_after_five_others():
    waiting = [chat("long", 1.95, "z", processed=100)] + [chat(f"a{n}", 1.9 - n / 100, "a") for n in range(7)]
    assert read(waiting, 8) == ["a0", "a1", "a2", "a3", "a4", "long", "a5", "a6"]


def fact(name, **options):
    return {"id": name, "text": f"fact {name}", **options}


class Store:
    """Stands for the memory: which facts are current, and the closest ones for each text."""

    def __init__(self, **closest):
        self.closest, self.gone, self.changed = closest, set(), {}

    def candidates(self, text, scope_id):
        return [fact(name) for name in self.closest[text] if name not in self.gone]

    def still_known(self, ids, scope_id):
        return {name: self.changed.get(name, fact(name)) for name in ids if name not in self.gone}


def shown(known, text, session_id="a", scope_id="private:owner"):
    return "".join(item["id"] for item in known.for_piece({"scope_id": scope_id, "session_id": session_id}, text))


def test_the_list_of_a_chat_keeps_its_beginning_and_grows_at_the_end():
    known = KnownFacts(Store(one="abc", two="cdb", three="ea"))
    assert [shown(known, text) for text in ("one", "two", "three")] == ["abc", "abcd", "abcde"]


def test_each_chat_has_its_own_list_and_a_text_without_one_gets_the_closest_facts():
    known = KnownFacts(Store(one="abc", two="cdb"))
    assert [shown(known, "one"), shown(known, "two", "b"), shown(known, "two", None), shown(known, "one", None)] == ["abc", "cdb", "cdb", "abc"]


def test_company_texts_get_the_closest_facts_only():
    known = KnownFacts(Store(one="abc", two="cdb"))
    assert [shown(known, text, scope_id="company") for text in ("one", "two")] == ["abc", "cdb"]


def test_a_list_that_would_grow_too_long_starts_afresh(monkeypatch):
    monkeypatch.setattr(known_facts, "KNOWN_LIMIT", 4)
    known = KnownFacts(Store(one="abc", two="cd", three="fc", four="cg"))
    assert [shown(known, text) for text in ("one", "two", "three", "four")] == ["abc", "abcd", "fc", "fcg"]


def test_facts_replaced_or_removed_meanwhile_are_no_longer_shown():
    store = Store(one="abc", two="cd")
    known = KnownFacts(store)
    shown(known, "one")
    store.gone.add("b")
    store.changed["a"] = fact("a", topic="new")
    facts = known.for_piece({"scope_id": "private:owner", "session_id": "a"}, "two")
    assert facts == [fact("a", topic="new"), fact("c"), fact("d")]


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def test_still_known_leaves_out_replaced_facts_records_and_other_scopes(memory):
    def store(text, scope_id="private:owner"):
        memory.apply(memory.capture("claude", text, text, scope_id=scope_id), [{"text": text, "topic": "tide"}], scope_id=scope_id)
        with memory.connect() as database:
            return database.execute("SELECT id FROM facts WHERE text = ?", (text,)).fetchone()[0]

    old, kept, company = store("Tide runs on birch"), store("Tide has two workers"), store("Tide is billed monthly", "company")
    new = memory.correct(old, "Tide runs on juniper now")
    record = Records(memory, Transcripts(memory, {"private"})).add_problem("Tide restarts at night")["id"]
    found = memory.still_known([old, kept, company, new, record, "missing"])
    assert set(found) == {kept, new} and found[kept]["text"] == "Tide has two workers"
    assert found[kept] in memory.candidates("Tide workers") and memory.still_known([]) == {}


def test_a_round_reads_a_chat_with_one_growing_list(memory):
    for number, name in enumerate("abab"):
        memory.capture("claude", f"turn {number}", session(f"Tide setting {number} is on"), session_id=name)
    lists = []

    def model(text, candidates):
        lists.append([item["text"] for item in candidates])
        return [{"text": f"Tide setting {len(lists)} is on", "topic": "tide", "occurred_at": None, "supersedes": None}]

    process_pending(memory, model)
    assert [len(items) for items in lists] == [0, 1, 2, 3] and memory.pending() == []
    assert lists[1] == lists[0] + ["Tide setting 1 is on"] and lists[3][:2] == lists[2]
