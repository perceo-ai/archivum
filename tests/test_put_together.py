"""Facts the model filled up from facts it already knew: stored, but they never hide another fact."""
import pytest
from test_read_late import EVENING, MORNING, NEW, NOON, OLD, Model, current, link, read

from archivum_v2.memory import Memory

HOST = {**OLD, "text": "The kiln service listens on port 7010", "topic": "project:kiln:port"}
OTHER = {**OLD, "text": "The beacon service listens on port 8445 behind Larkspur", "topic": "project:beacon:port"}
WRONG = {"text": "The kiln service listens on port 8445 behind Larkspur", "topic": "project:kiln:port", "occurred_at": "2026-03-04"}
FROM_NOON = f"[{NOON}] user: is the kiln service up again?"


def tell(memory, name, at, *facts):
    """Read a text that says the facts itself."""
    return read(memory, name, at, *facts, text=f"[{at}] user: " + ". ".join(fact["text"] for fact in facts))


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    # Other facts, so that a word in one or two of them counts as rare.
    for number in range(4):
        tell(memory, f"filler {number}", MORNING, {**OLD, "text": f"The garden diary has a chapter about herb {number}", "topic": None})
    return memory


def others(memory):
    return {text for text in current(memory) if not text.startswith("The garden diary")}


def put_together(memory):
    """The facts that no text states itself, in any copy of them."""
    with memory.connect() as database:
        stated = database.execute("SELECT f.text, EXISTS (SELECT 1 FROM put_together p WHERE p.fact_id = f.id AND p.source_id = fs.source_id) "
                                  "FROM facts f JOIN fact_sources fs ON fs.fact_id = f.id").fetchall()
    return {text for text, _ in stated} - {text for text, marked in stated if not marked}


def test_a_wrong_combination_does_not_hide_a_true_fact(memory):
    tell(memory, "ports", MORNING, HOST, OTHER)
    _, model = read(memory, "noon", NOON, {**WRONG, "supersedes": HOST["text"]}, text=FROM_NOON)
    assert model.asked == [] and others(memory) == {HOST["text"], OTHER["text"], WRONG["text"]}
    assert put_together(memory) == {WRONG["text"]} and link(memory) == []


def test_a_wrong_combination_does_not_hide_a_true_fact_that_is_read_later(memory):
    tell(memory, "ports", MORNING, OTHER)
    read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    _, model = tell(memory, "early", MORNING, HOST)
    assert model.asked == [] and others(memory) == {HOST["text"], OTHER["text"], WRONG["text"]}


@pytest.mark.parametrize("text", [
    f"[{NOON}] user: the tide app is on the new machine now",
    f"[{NOON}] user: it runs on juniper now",
    f"[{NOON}] user: tide's app moved to juniper",
])
def test_a_name_that_was_filled_in_is_stored_and_can_replace_the_old_fact(memory, text):
    tell(memory, "morning", MORNING, OLD, {**OLD, "text": "Juniper is the new machine", "topic": "machine:juniper"})
    read(memory, "noon", NOON, {**NEW, "supersedes": OLD["text"]}, text=text)
    assert NEW["text"] in current(memory) and OLD["text"] not in current(memory) and put_together(memory) == set()


def test_a_right_combination_of_two_known_names_is_still_stored(memory):
    tell(memory, "morning", MORNING, {**OLD, "text": "Sasha looks after the tide app on juniper", "topic": "person:sasha"})
    said = {**OLD, "text": "Sasha will restart juniper on Friday", "topic": None}
    read(memory, "noon", NOON, said, text=f"[{NOON}] user: ask them to restart it on Friday")
    assert said["text"] in current(memory) and put_together(memory) == {said["text"]}


@pytest.mark.parametrize("text", [
    f"[{NOON}] user: kiln moved to port 8445 behind larkspur",  # what it says is in the text itself
    f"[{NOON}] user: kiln moved to port 8445\n\n[{NOON}] assistant: Done, it is behind Larkspur too.",
])
def test_words_of_the_text_itself_are_never_suspicious(memory, text):
    tell(memory, "ports", MORNING, HOST, OTHER)
    read(memory, "noon", NOON, {**WRONG, "supersedes": HOST["text"]}, text=text)
    assert HOST["text"] not in current(memory) and put_together(memory) == set()


def test_a_number_that_no_known_fact_has_is_not_suspicious(memory):
    tell(memory, "ports", MORNING, HOST)
    read(memory, "noon", NOON, {**WRONG, "text": "The kiln service listens on port 9050", "supersedes": HOST["text"]}, text=FROM_NOON)
    assert HOST["text"] not in current(memory) and put_together(memory) == set()


def test_the_words_of_the_fact_that_is_updated_are_not_suspicious(memory):
    tell(memory, "ports", MORNING, {**HOST, "text": "The kiln service listens on port 7010 behind Quillon"})
    update = {**HOST, "text": "The kiln service listens on port 9050 behind Quillon", "supersedes": "The kiln service listens on port 7010 behind Quillon"}
    read(memory, "noon", NOON, update, text=f"[{NOON}] user: kiln is on 9050 now")
    assert "The kiln service listens on port 7010 behind Quillon" not in current(memory) and put_together(memory) == set()


def test_a_known_fact_repeated_word_for_word_is_not_put_together(memory):
    tell(memory, "ports", MORNING, OTHER)
    read(memory, "noon", NOON, {**OTHER, "occurred_at": "2026-03-05"}, text=FROM_NOON)
    assert put_together(memory) == set()


def test_words_spread_over_several_known_facts_or_in_many_of_them_are_not_enough(memory):
    tell(memory, "names", MORNING, {**OLD, "text": "Sasha drinks tea", "topic": None}, {**OLD, "text": "Juniper is loud", "topic": None})
    read(memory, "noon", NOON, {**OLD, "text": "Sasha restarted juniper", "topic": None}, {**OLD, "text": "The garden diary has a new chapter", "topic": None},
         text=f"[{NOON}] user: they did it")
    assert put_together(memory) == set()


def test_a_fact_that_a_text_really_states_later_is_no_longer_suspicious(memory):
    tell(memory, "ports", MORNING, OTHER)
    read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    read(memory, "evening", EVENING, WRONG, text=f"[{EVENING}] user: kiln is on port 8445 behind larkspur")
    assert put_together(memory) == set()
    tell(memory, "early", MORNING, HOST)
    assert HOST["text"] not in current(memory)


def test_it_can_itself_be_replaced_and_leaves_no_mark_when_deleted(memory):
    tell(memory, "ports", MORNING, OTHER)
    source, _ = read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    right = {**HOST, "supersedes": WRONG["text"]}
    tell(memory, "evening", EVENING, right)
    assert WRONG["text"] not in current(memory)
    memory.delete_source(source)
    assert put_together(memory) == set()


def test_a_reader_that_returns_nonsense_fails_as_before(memory):
    source = memory.capture("claude", "bad", FROM_NOON)
    from archivum_v2.api import process_pending
    process_pending(memory, lambda text, candidates: ["no fact"])
    assert memory.source_status(source) == "failed"


# A repeat is judged like any other fact: the model is shown marked facts too.

def test_the_mark_stays_when_the_model_only_repeats_the_fact(memory):
    tell(memory, "ports", MORNING, HOST, OTHER)
    read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    _, model = read(memory, "evening", EVENING, {**WRONG, "supersedes": HOST["text"]}, text=f"[{EVENING}] user: kiln still up?")
    assert model.asked == [] and put_together(memory) == {WRONG["text"]} and HOST["text"] in current(memory)


@pytest.mark.parametrize("day", ["04", "05"])
def test_a_repeat_of_a_wrong_combination_hides_nothing_that_is_read_later(memory, day):
    tell(memory, "ports", MORNING, OTHER)
    read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    read(memory, "evening", EVENING, {**WRONG, "occurred_at": f"2026-03-{day}"}, text=f"[{EVENING}] user: kiln still up?")
    tell(memory, "early", MORNING, HOST)
    assert HOST["text"] in current(memory) and put_together(memory) == {WRONG["text"]}


# The mark belongs to the text, not to the fact: another text may really state the same.

BEFORE, LATER = "2026-03-04T08:00:00.000Z", "2026-03-04T10:00:00.000Z"


@pytest.mark.parametrize("noon_first", [True, False])
def test_a_fact_that_was_true_before_does_not_become_newer_by_being_put_together_again(memory, noon_first):
    tell(memory, "ports", BEFORE, OTHER)
    texts = [lambda: read(memory, "noon", NOON, WRONG, text=FROM_NOON), lambda: tell(memory, "morning", MORNING, WRONG)]
    for text in texts if noon_first else reversed(texts):
        text()
    tell(memory, "later", LATER, HOST)  # it changed at ten, and noon does not say otherwise
    assert HOST["text"] in current(memory)


def test_the_mark_is_back_when_the_text_that_stated_it_is_deleted(memory):
    tell(memory, "ports", MORNING, OTHER)
    read(memory, "noon", NOON, WRONG, text=FROM_NOON)
    source, _ = tell(memory, "evening", EVENING, WRONG)
    assert put_together(memory) == set()
    memory.delete_source(source)
    assert put_together(memory) == {WRONG["text"]}
    tell(memory, "early", MORNING, HOST)
    assert HOST["text"] in current(memory)


def test_a_later_piece_does_not_mark_what_an_earlier_piece_of_the_text_said(memory):
    tell(memory, "ports", MORNING, OTHER)
    source = memory.capture("claude", "noon", f"[{NOON}] user: kiln is where beacon is\n\n[{NOON}] user: is it up?")
    memory.apply(source, [WRONG], processed=60)
    memory.apply(source, [{**WRONG, "put_together": True}])
    assert put_together(memory) == set()


# What the updated fact excuses, and which numbers a text has.

def test_naming_the_fact_the_details_come_from_excuses_nothing(memory):
    tell(memory, "ports", MORNING, HOST, OTHER)
    _, model = read(memory, "noon", NOON, {**WRONG, "supersedes": OTHER["text"]}, text=FROM_NOON)
    assert model.asked == [] and others(memory) == {HOST["text"], OTHER["text"], WRONG["text"]}


def test_the_words_of_the_updated_fact_are_excused_when_another_fact_has_them_too(memory):
    old = {**HOST, "text": "The kiln service listens on port 7010 behind Quillon Larkspur"}
    tell(memory, "ports", MORNING, old, {**OTHER, "text": "The beacon service listens on port 8445 behind Quillon Larkspur"})
    read(memory, "noon", NOON, {**old, "text": "The kiln service listens on port 9050 behind Quillon Larkspur", "supersedes": old["text"]},
         text=f"[{NOON}] user: kiln is on 9050 now")
    assert old["text"] not in current(memory) and put_together(memory) == set()


@pytest.mark.parametrize("stated, stored", [("8,445", "8445"), ("8445", "8,445"), ("8445/tcp", "8445"), ("10.0.0.5:8445", "8445")])
def test_a_number_may_be_written_in_another_way(memory, stated, stored):
    tell(memory, "ports", MORNING, HOST, {**OTHER, "text": f"The beacon service listens on port {stored}"})
    read(memory, "noon", NOON, {**WRONG, "text": f"The kiln service listens on port {stored}", "supersedes": HOST["text"]}, text=f"[{NOON}] user: kiln moved to {stated}")
    assert HOST["text"] not in current(memory) and put_together(memory) == set()


@pytest.mark.parametrize("longer", ["5184451", "18445", "84450"])
def test_a_part_of_a_longer_number_is_not_the_number(memory, longer):
    tell(memory, "ports", MORNING, HOST, OTHER)
    read(memory, "noon", NOON, {**WRONG, "text": "The kiln service listens on port 8445", "supersedes": HOST["text"]}, text=f"[{NOON}] user: commit {longer} is out, kiln up?")
    assert HOST["text"] in current(memory)
