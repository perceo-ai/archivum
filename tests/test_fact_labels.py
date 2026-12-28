import json

import httpx
import pytest

from archivum_v2.api import BRIEF_CHARS, brief_text, process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.fact_labels import LABELS, label_of, ordered
from archivum_v2.memory import Memory


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "test.sqlite")
    memory.use_labels = True
    return memory


def tell(memory, name, *facts):
    memory.capture("claude", name, f"note {name}")
    process_pending(memory, lambda text, known: [{"text": text_, "topic": f"project:orchard:{name}-{number}", "label": label}
                                                 for number, (text_, label) in enumerate(facts)])
    assert not memory.pending()


def lines(memory, **query):
    return [line[2:].split(" (by")[0].split(" (source")[0] for line in brief_text(memory, repo="orchard", **query).splitlines() if line.startswith("- ")]


def test_only_known_labels_count():
    assert [label_of(value) for value in ("rule", " Event ", "misc", "", None, 3, ["rule"])] == ["rule", "event", None, None, None, None, None]


def test_the_model_is_asked_for_labels_only_when_wanted(monkeypatch):
    asked = []

    def answer(url, **options):
        asked.append(options["json"]["messages"][0]["content"])
        reply = {"facts": [{"f": "Orchard runs on juniper.", "c": "state"}, {"f": "The owner wants tea.", "c": "wish"}, {"f": "Orchard is red."}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", answer)
    plain, labelled = (Extractor("http://llm.example/v1", "key", "model", labels=wanted)("a note", []) for wanted in (False, True))
    assert "its kind" not in asked[0] and "its kind" in asked[1]
    assert not any("label" in fact for fact in plain)
    assert [fact["label"] for fact in labelled] == ["state", None, None]


def test_rules_come_first_and_progress_last(memory):
    tell(memory, "a", ("The owner wants pushes batched.", "rule"), ("Orchard runs on juniper.", "state"), ("Orchard uses Redis.", None),
         ("Orchard PR #9 is waiting.", "progress"), ("Orchard moved to juniper in May.", "event"))
    assert lines(memory) == ["Orchard moved to juniper in May.", "The owner wants pushes batched.", "Orchard uses Redis.", "Orchard runs on juniper.",
                             "Orchard PR #9 is waiting."]


@pytest.mark.parametrize("label", [*LABELS, None])
def test_no_label_takes_a_fact_out_of_a_brief(memory, label):
    """Whatever the model calls them, the facts shown without labels are all still there."""
    tell(memory, "rules", *((f"Orchard rule {number}.", "rule") for number in range(20)))
    tell(memory, "new", *((f"Orchard fact {number}.", None) for number in range(12)))
    before = lines(memory)[-10:]
    tell(memory, "again", *((f"Orchard fact {number}.", label) for number in range(12)))
    now = lines(memory)
    assert set(before) <= set(now) and len(set(now)) == len(now) <= 15


def test_an_older_rule_is_added_beside_newer_progress_talk(memory):
    tell(memory, "old", ("The owner wants pushes batched.", "rule"))
    tell(memory, "new", *((f"Orchard PR #{number} is waiting.", "progress") for number in range(60)))
    assert lines(memory)[0] == "The owner wants pushes batched." and len(lines(memory)) == 11


def test_the_brief_stays_within_its_length(memory):
    tell(memory, "long", *((f"Orchard rule {number}: " + "word " * 60, "rule") for number in range(30)))
    assert len(brief_text(memory, repo="orchard")) <= BRIEF_CHARS


def test_added_facts_must_fit():
    facts = [{"id": number} for number in range(6)]
    labels = {0: "progress", 2: "state", 3: "rule", 4: "event", 5: "decision"}
    assert [fact["id"] for fact in ordered(facts[:2], facts[2:], labels, 10, lambda fact: 4)] == [3, 4, 1, 0]


def test_a_repeat_called_progress_keeps_the_better_label(memory):
    for name, label in (("a", "event"), ("b", "progress"), ("c", "rule")):
        tell(memory, name, ("Orchard went live.", label))
        assert set(memory.labels(fact["id"] for fact in memory.recall())) and set(memory.labels(fact["id"] for fact in memory.recall()).values()) == {"rule" if label == "rule" else "event"}


def test_the_answer_to_a_question_stays_before_newer_rules(memory):
    tell(memory, "old", ("The copper kettle backup server is basalt.", "state"), ("The copper kettle backup server has two disks.", "state"))
    tell(memory, "new", *((f"The owner wants tea number {number}.", "rule") for number in range(12)))
    found = [line for line in brief_text(memory, q="copper kettle backup server").splitlines() if line.startswith("- ")]
    assert all("backup server" in line for line in found[:2]) and len(found) == 10


def test_switched_off_the_brief_is_as_before(memory):
    tell(memory, "old", ("The owner wants pushes batched.", "rule"))
    tell(memory, "new", *((f"Orchard PR #{number} is waiting.", "progress") for number in range(12)))
    memory.use_labels = False
    assert lines(memory) == [f"Orchard PR #{number} is waiting." for number in range(11, 1, -1)]


def test_labels_change_neither_recall_nor_history(memory, tmp_path):
    other = Memory(tmp_path / "other.sqlite")
    for one, label in ((memory, "progress"), (other, None)):
        tell(one, "a", ("The owner wants pushes batched.", label), ("Orchard runs on juniper.", label))
    assert [fact["text"] for fact in memory.recall("orchard pushes")] == [fact["text"] for fact in other.recall("orchard pushes")]
    assert len(memory.history()) == len(other.history()) == 2


def test_a_deleted_text_takes_its_labels_along(memory):
    tell(memory, "a", ("Orchard runs on juniper.", "state"))
    memory.delete_source(memory.recall()[0]["source_id"])
    with memory.connect() as database:
        assert database.execute("SELECT COUNT(*) FROM fact_labels").fetchone()[0] == 0
