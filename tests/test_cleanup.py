import json
import random
import stat

import pytest

from archivum_v2.cleanup import apply, contents, main, plan, undo
from archivum_v2.knowledge_map import KnowledgeMap
from archivum_v2.memory import Memory

MANAGER, OWNER = "From Willow (agent manager). Orchard news for the owner.", "what is new in orchard"
OLD, NEW = "The owner was informed that the Orchard export writes semicolons.", "The Orchard export writes semicolons."


def tell(memory, name, message, *facts, day="2026-08-01", occurred_at=None):
    memory.capture("claude", name, f"[{day}T10:00:00.000Z] user: {message}\n[{day}T10:01:00.000Z] assistant: Done." if message else "a note")
    memory.apply(memory.pending()[0]["id"], [{"text": text, "topic": f"project:orchard:{name}-{number}", "occurred_at": occurred_at} for number, text in enumerate(facts)])


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "test.sqlite")
    tell(memory, "manager", MANAGER, OLD, "The owner wants no pushes on Fridays.", "Orchard PR #93 is pushed and all 412 tests pass.", "Orchard keeps backups for a week.")
    tell(memory, "typed", OWNER, "The owner was informed that Orchard has a new icon.", "The owner wants short answers.")
    return memory


def planned(memory):
    with memory.connect() as database:
        return plan(database, ("Willow",))


def everything(memory):
    with memory.connect() as database:
        return contents(database)


def current(memory):
    return {fact["text"] for fact in memory.recall(limit=100)}


def source(memory, name):
    with memory.connect() as database:
        return database.execute("SELECT id FROM sources WHERE external_id = ?", (name,)).fetchone()[0]


def test_only_what_the_owner_was_informed_of_changes(memory):
    assert [(change["old"], change["new"]) for change in planned(memory)] == [(OLD, NEW)]


@pytest.mark.parametrize("message, text", [
    (OWNER, "The owner was informed that Orchard moved to juniper."),
    (None, "The owner was informed that Orchard moved to juniper."),  # a note: no certain speaker
    (MANAGER, "The owner was informed on 2026-08-01 that Orchard moved to juniper."),  # its only date
    (MANAGER, "The owner was informed that Orchard should move to juniper."),
    (MANAGER, "The owner was informed that the owner wants tea."),
    (MANAGER, "The owner was informed that Orchard keeps backups for a week."),  # stored already
])
def test_what_is_not_certain_stays(memory, message, text):
    tell(memory, "more", message, text)
    assert text not in {change["old"] for change in planned(memory)}


def test_a_date_that_is_also_stored_may_go(memory):
    tell(memory, "more", MANAGER, "The owner was informed on 2026-08-01 that Orchard moved to juniper.", occurred_at="2026-08-01")
    assert "Orchard moved to juniper." in {change["new"] for change in planned(memory)}


def test_what_the_owner_said_in_another_text_stays(memory):
    tell(memory, "more", OWNER, OLD, day="2026-08-02")
    assert planned(memory) == []


def test_apply_and_undo(memory):
    before, shown = everything(memory), current(memory)
    run, done = apply(memory, planned(memory))
    assert done == {"changed": 1} and current(memory) == shown - {OLD} | {NEW}
    assert [fact["text"] for fact in memory.recall("semicolons")] == [NEW] and OLD not in {fact["text"] for fact in memory.recall("informed")}
    assert next(fact for fact in memory.history() if fact["text"] == NEW)["text_before"] == OLD
    assert undo(memory, run) == 1 and everything(memory) == before
    with pytest.raises(ValueError):
        undo(memory, run)


def test_what_changed_since_the_plan_stays(memory):
    changes = planned(memory)
    tell(memory, "more", OWNER, OLD, day="2026-08-02")
    assert apply(memory, changes)[1] == {"left alone": 1} and OLD in current(memory)


def test_new_words_stored_since_the_plan_are_not_doubled(memory):
    changes = planned(memory)
    tell(memory, "more", MANAGER, NEW)
    assert apply(memory, changes)[1] == {"left alone": 1} and {OLD, NEW} <= current(memory)


@pytest.mark.parametrize("message", [OWNER, MANAGER])
def test_what_a_later_text_said_in_the_new_words_stays_after_the_undo(memory, message):
    before = everything(memory)
    run, _ = apply(memory, planned(memory))
    tell(memory, "later", message, NEW, day="2026-08-02")
    undo(memory, run)
    facts, later = {fact["text"]: fact for fact in memory.recall(limit=100)}, source(memory, "later")
    assert facts[NEW]["source_ids"] == [later] and later not in facts[OLD]["source_ids"]
    memory.delete_source(later)
    assert everything(memory) == before  # nothing of the later text was left in the old fact


def test_new_words_with_a_newer_date_stay_beside_the_old_ones(memory):
    run, _ = apply(memory, planned(memory))
    tell(memory, "later", OWNER, NEW, day="2026-08-02")
    tell(memory, "dated", OWNER, NEW, day="2026-08-03", occurred_at="2026-08-03")
    undo(memory, run)
    facts = {fact["text"]: fact for fact in memory.recall(limit=100)}
    assert set(facts[NEW]["source_ids"]) == {source(memory, "later"), source(memory, "dated")} and facts[OLD]["source_ids"] == [source(memory, "manager")]


def test_what_was_replaced_meanwhile_does_not_come_back(memory):
    run, _ = apply(memory, planned(memory))
    tell(memory, "later", OWNER, NEW, day="2026-08-02")
    memory.correct(next(fact for fact in memory.recall(limit=100) if fact["text"] == NEW)["id"], "The Orchard export writes commas.")
    undo(memory, run)
    assert not {OLD, NEW} & current(memory) and {OLD, NEW} <= {fact["text"] for fact in memory.history()}


def test_a_deleted_text_does_not_come_back_with_the_undo(memory):
    run, _ = apply(memory, planned(memory))
    tell(memory, "later", OWNER, NEW, day="2026-08-02")
    memory.delete_source(source(memory, "manager"))
    assert undo(memory, run) == 0
    assert NEW in current(memory) and OLD not in {fact["text"] for fact in memory.history()}


def test_a_text_that_is_still_read_waits(memory):
    changes = planned(memory)
    with memory.connect() as database:
        database.execute("UPDATE sources SET status = 'pending' WHERE external_id = 'manager'")
    assert planned(memory) == [] and apply(memory, changes)[1] == {"left alone": 1}


@pytest.mark.parametrize("seed", range(25))
def test_after_the_undo_all_is_as_if_there_had_been_no_cleanup(tmp_path, seed):
    """The same random texts, repeats and deletions, once with a cleanup in between that is undone and once without."""
    seen = []
    for cleaned in (True, False):
        chance, memory = random.Random(seed), Memory(tmp_path / f"{cleaned}.sqlite")
        old, new = [f"The owner was informed that part {n} is ready to use." for n in range(4)], [f"Part {n} is ready to use." for n in range(4)]
        for name in range(4):
            tell(memory, f"first-{name}", MANAGER, *chance.sample(old, 2))
        run = apply(memory, planned(memory))[0] if cleaned else None
        for name in range(6):
            tell(memory, f"later-{name}", chance.choice([OWNER, MANAGER]), chance.choice(new), day=f"2026-08-1{name}", occurred_at=chance.choice([None, f"2026-08-1{name}"]))
            if chance.random() < 0.3:
                gone = chance.choice([f"first-{chance.randrange(4)}", f"later-{chance.randrange(name + 1)}"])
                with memory.connect() as database:
                    row = database.execute("SELECT id FROM sources WHERE external_id = ?", (gone,)).fetchone()
                if row:
                    memory.delete_source(row[0])
        if cleaned:
            undo(memory, run)
        with memory.connect() as database:
            names = dict(database.execute("SELECT id, external_id FROM sources"))
        facts = memory.recall(limit=100)
        seen.append((sorted(fact["text"] for fact in facts), {(text, names[one]) for text in {fact["text"] for fact in facts}
                                                              for fact in memory.history() if fact["text"] == text for one in fact["source_ids"]}))
    assert seen[0] == seen[1]


def test_the_later_run_is_undone_first(memory):
    before = everything(memory)
    first, _ = apply(memory, planned(memory))
    fact = next(fact for fact in memory.recall(limit=100) if fact["text"] == NEW)
    second, _ = apply(memory, [{"id": fact["id"], "old": NEW, "new": "Orchard exports have semicolons.", "sources": fact["source_ids"]}])
    with pytest.raises(ValueError, match=second):
        undo(memory, first)
    undo(memory, second)
    undo(memory, first)
    assert everything(memory) == before


def test_a_failure_changes_nothing(memory):
    before, changes = everything(memory), planned(memory)
    with pytest.raises(KeyError):
        apply(memory, [*changes, {"id": "x"}])
    assert everything(memory) == before


def test_the_map_shows_the_new_words(memory):
    found = KnowledgeMap(memory)
    found._refresh()
    before = found.version
    apply(memory, planned(memory))
    found._refresh()
    assert found.version != before


def test_the_commands(memory, tmp_path, capsys):
    path, file, before = str(memory.path), tmp_path / "plan.json", everything(memory)
    main(["plan", path, str(file), "--kind", "informed"])
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and capsys.readouterr().out == "1 facts would change\n"
    main(["try", path, str(file)])
    result = json.loads(capsys.readouterr().out)
    assert result["different afterwards"] == [] and result["restored"] == 1 and everything(memory) == before
    main(["apply", path, str(file)])
    run = capsys.readouterr().out.split()[1].rstrip(":")
    main(["runs", path])
    assert run in capsys.readouterr().out
    main(["undo", path, run])
    assert everything(memory) == before


ALONE = "From Willow (agent manager). For Orchard do it like this."
WISH, WILLOWS = "The owner wants no pushes on Mondays.", "Willow wants no pushes on Mondays."


def credits(memory):
    with memory.connect() as database:
        return {change["old"]: change["new"] for change in plan(database, ("Willow", "Berlin"), "credit")}


@pytest.mark.parametrize("old, new", [
    (WISH, WILLOWS),
    ("The owner Willow approved the Orchard icon.", "Willow approved the Orchard icon."),
    ("The owner's rule is to batch pushes.", "Willow's rule is to batch pushes."),
])
def test_a_managers_own_wish_is_credited_to_them(memory, old, new):
    tell(memory, "alone", ALONE, old)
    assert credits(memory) == {old: new}


AND = "\n[2026-08-01T10:00:30.000Z] user: "


@pytest.mark.parametrize("message, wish", [
    (OWNER, WISH),
    (None, WISH),
    (ALONE + " The owner said so.", WISH),  # may pass on the owner's decision
    (ALONE + " Your user said so.", WISH),
    (ALONE + "\n[2026-08-01T10:00:30.000Z] assistant: As the owner decided.", WISH),
    (ALONE + "\n[2026-08-01T10:00:30.000Z] assistant: You chose Mondays in the dialog.", WISH),
    (ALONE + AND + "From Berlin (agent manager). Yes.", WISH),
    (ALONE + AND + "[Archductor] Sent automatically\n\nContinue.", WISH),
    (ALONE + AND + OWNER, WISH),
    ("From Ada (agent manager). For Orchard do it like this.", WISH),  # not one of the managers the server knows
    ("[Archductor] Sent by agent: berlin-review (chat #7)\n\nDo it like this.", WISH),
    ("[Archivum] Summary of the session\nDo it like this.", WISH),
    (ALONE, "The owner Willow wants the owner to be asked first."),
    (ALONE, "Orchard has a rule about Mondays."),
    (ALONE, "The owner Berlin wants two workers."),  # the name in the fact is another one than the sender's
    (ALONE, "The owner (Berlin) wants two workers."),
    (ALONE, "The owner, Berlin, wants two workers."),
    (ALONE, "The owner Willow Smith wants two workers."),
])
def test_what_may_be_the_owners_or_another_ones_stays(memory, message, wish):
    tell(memory, "more", message, wish)
    assert credits(memory) == {}


def test_a_wish_that_the_owner_or_another_manager_also_stated_stays(memory):
    for name, message in (("a", ALONE), ("b", ALONE.replace("Willow", "Berlin"))):
        tell(memory, name, message, WISH)
    tell(memory, "c", ALONE, "The owner wants tea at four.")
    tell(memory, "d", OWNER, "The owner wants tea at four.", day="2026-08-02", occurred_at="2026-08-02")  # a row of its own
    assert credits(memory) == {}


def test_credits_are_undone_like_the_other_kind(memory):
    tell(memory, "alone", ALONE, WISH)
    before = everything(memory)
    informed, _ = apply(memory, planned(memory))
    with memory.connect() as database:
        changes = plan(database, ("Willow",), "credit")
    credit, done = apply(memory, changes)
    assert done == {"changed": 1} and {NEW, WILLOWS} <= current(memory)
    tell(memory, "later", ALONE, WILLOWS, day="2026-08-02")
    undo(memory, credit)
    assert {NEW, WISH, WILLOWS} <= current(memory)  # the later text said so itself
    memory.delete_source(source(memory, "later"))
    undo(memory, informed)
    assert everything(memory) == before


def test_plan_needs_a_kind(memory, tmp_path, capsys):
    for arguments in (["plan", str(memory.path), str(tmp_path / "plan.json")], ["runs", str(memory.path), "--kind", "credit"]):
        with pytest.raises(SystemExit):
            main(arguments)
