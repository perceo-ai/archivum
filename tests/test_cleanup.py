import json
import sqlite3
import stat

import pytest

from archivum_v2.api import process_pending
from archivum_v2.cleanup import KINDS, apply, contents, main, plan, try_on_copy, undo
from archivum_v2.knowledge_map import KnowledgeMap
from archivum_v2.memory import Memory

MANAGER, OWNER = "From Willow (agent manager). Orchard news for the owner.", "what is new in orchard"
FACTS = {
    "manager": ("The owner wants no pushes on Fridays.", "The owner was informed that the Orchard export writes semicolons.",
                "The owner was informed on 2026-08-01 that Orchard moved to juniper.", "Orchard PR #93 is pushed and all 412 tests pass.", "Orchard keeps backups for a week."),
    "owner": ("The owner wants short answers.", "The owner was informed that Orchard has a new icon.", "Orchard PR #94 is pushed and all 413 tests pass."),
    "naming": ("The owner wants to fix the Orchard login.",),
    "again": ("Orchard keeps the backups for a week.",),
}


def tell(memory, name, message, *facts, day="2026-08-01"):
    memory.capture("claude", name, f"[{day}T10:00:00.000Z] user: {message}\n[{day}T10:01:00.000Z] assistant: Done.")
    # Stored directly, as before the rules about who said what.
    memory.apply(memory.pending()[0]["id"], [{"text": text, "topic": f"project:orchard:{name}-{number}", "occurred_at": None} for number, text in enumerate(facts)])


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "test.sqlite")
    for name, message in (("manager", MANAGER), ("owner", OWNER), ("naming", "Name a coding task from the request below."), ("again", MANAGER)):
        tell(memory, name, message, *FACTS[name])
    return memory


def planned(memory):
    with memory.connect() as database:
        return plan(database)


def everything(memory):
    with memory.connect() as database:
        return contents(database)


def current(memory):
    return {fact["text"] for fact in memory.recall(limit=100)}


def test_what_is_planned(memory):
    found = {(change["kind"], change["old"], change["new"]) for change in planned(memory)}
    assert {one for one in found if one[0] != "repeat"} == {
        ("credit", "The owner wants no pushes on Fridays.", "According to Willow, the owner wants no pushes on Fridays."),
        ("informed", "The owner was informed that the Orchard export writes semicolons.", "The Orchard export writes semicolons."),
        ("progress", "Orchard PR #93 is pushed and all 412 tests pass.", None),
        ("naming", "The owner wants to fix the Orchard login.", None)}  # the dated one would lose its only date
    assert [kind for kind, _, _ in found].count("repeat") == 1


@pytest.mark.parametrize("name, message, fact", [
    ("typed", OWNER, "The owner wants no pushes on Fridays."),
    ("quoted", "please keep to this: no pushes on Fridays", "The owner was informed that the Orchard export writes semicolons."),
])
def test_what_the_owner_may_have_said_in_any_text_stays(memory, name, message, fact):
    tell(memory, name, message, fact, day="2026-08-02")
    assert fact not in {change["old"] for change in planned(memory)}


def test_notes_and_corrections_stay(memory):
    memory.capture("claude", "note", "The owner was informed that Orchard is old.")
    process_pending(memory, lambda text, known: [{"text": "The owner was informed that Orchard is old.", "topic": None}])
    fact = next(fact for fact in memory.recall(limit=100) if fact["text"].startswith("Orchard PR #93"))
    memory.correct(fact["id"], "Orchard PR #93 is pushed and all 411 tests pass.")
    assert not {change["old"] for change in planned(memory)} & {"The owner was informed that Orchard is old.", "Orchard PR #93 is pushed and all 411 tests pass."}


def test_numbered_parts_are_no_repeat(memory):
    tell(memory, "parts", MANAGER, "Work package WP-01 is about the login.", "Work package WP-02 is about the login.")
    assert not any("WP-0" in change["old"] for change in planned(memory))


def test_apply_and_undo(memory):
    before, shown = everything(memory), current(memory)
    run, done = apply(memory, planned(memory), list(KINDS))
    assert done == {"naming": 1, "repeat": 1, "progress": 1, "credit": 1, "informed": 1}
    assert len(everything(memory)["facts"]) == len(before["facts"])  # nothing is deleted
    assert "According to Willow, the owner wants no pushes on Fridays." in current(memory) and len(current(memory)) == len(shown) - 3
    assert [fact["text"] for fact in memory.recall("semicolons")] == ["The Orchard export writes semicolons."]
    assert not memory.recall("login") and not memory.recall("informed semicolons")[0]["text"].startswith("The owner was")
    history = {fact["text"]: fact for fact in memory.history()}
    assert history["The Orchard export writes semicolons."]["text_before"].startswith("The owner was informed")
    assert history["The owner wants to fix the Orchard login."]["hidden_because"] == "naming"
    assert undo(memory, run) == 5
    assert everything(memory) == before and current(memory) == shown
    with pytest.raises(ValueError):
        undo(memory, run)


def test_only_the_chosen_kinds(memory):
    _, done = apply(memory, planned(memory), ["informed"])
    assert done == {"informed": 1}
    with pytest.raises(ValueError):
        apply(memory, planned(memory), ["all"])


def test_what_changed_since_the_plan_stays(memory):
    changes = planned(memory)
    tell(memory, "typed", OWNER, "The owner wants no pushes on Fridays.", "Orchard PR #93 is pushed and all 412 tests pass.", day="2026-08-02")
    tell(memory, "other", MANAGER, "The Orchard export writes semicolons.")
    _, done = apply(memory, changes, ["credit", "progress", "informed"])
    assert done == {"left alone": 3} and "The owner wants no pushes on Fridays." in current(memory)


def test_undo_keeps_what_came_later(memory):
    run, _ = apply(memory, planned(memory), list(KINDS))
    fact = next(fact for fact in memory.recall(limit=100) if fact["text"].startswith("According to"))
    memory.correct(fact["id"], "Orchard has no rule about Fridays.")
    tell(memory, "later", OWNER, "Orchard is written in Rust.", day="2026-08-03")
    undo(memory, run)
    assert {"Orchard has no rule about Fridays.", "Orchard is written in Rust."} <= current(memory)
    assert "The owner wants no pushes on Fridays." not in current(memory)  # corrected, and kept in the history
    assert "The owner wants no pushes on Fridays." in {fact["text"] for fact in memory.history()}


def test_a_hidden_fact_that_is_said_again_is_shown(memory):
    run, _ = apply(memory, planned(memory), ["naming"])
    assert "The owner wants to fix the Orchard login." not in current(memory)
    tell(memory, "typed", OWNER, "The owner wants to fix the Orchard login.", day="2026-08-02")
    assert "The owner wants to fix the Orchard login." in current(memory)


def test_a_hidden_repeat_is_shown_when_the_other_one_is_deleted(memory):
    change = next(change for change in planned(memory) if change["kind"] == "repeat")
    apply(memory, [change], ["repeat"])
    kept = next(fact for fact in memory.recall(limit=100) if fact["id"] == change["same_as"])
    assert change["old"] not in current(memory)
    memory.delete_source(kept["source_id"])
    assert change["old"] in current(memory)


def test_the_map_leaves_hidden_facts_out(memory):
    found = KnowledgeMap(memory)
    found._refresh()
    before = len(found.facts)
    apply(memory, planned(memory), ["naming", "progress"])
    found._refresh()
    assert len(found.facts) < before


def test_the_commands(memory, tmp_path, capsys):
    path, file, before = str(memory.path), tmp_path / "plan.json", everything(memory)
    main(["plan", path, str(file)])
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and "pushes" not in capsys.readouterr().out
    main(["try", path, str(file)])
    result = json.loads(capsys.readouterr().out)
    assert result["different afterwards"] == [] and result["restored"] == 5 and everything(memory) == before
    main(["apply", path, str(file), "--kinds", "credit,naming"])
    run = capsys.readouterr().out.split()[1].rstrip(":")
    main(["runs", path])
    assert run in capsys.readouterr().out
    main(["undo", path, run])
    assert everything(memory) == before


def test_the_previous_version_can_still_read_the_database(memory):
    apply(memory, planned(memory), list(KINDS))
    with sqlite3.connect(memory.path) as database:
        assert database.execute("SELECT COUNT(*) FROM facts WHERE text LIKE 'According to Willow%'").fetchone()[0] == 1


def test_a_failure_changes_nothing(memory):
    before, changes = everything(memory), planned(memory)
    with pytest.raises(KeyError):
        apply(memory, [*changes, {"id": "x", "kind": "credit"}], list(KINDS))
    assert everything(memory) == before
    assert try_on_copy(memory.path, changes, list(KINDS))["different afterwards"] == []
