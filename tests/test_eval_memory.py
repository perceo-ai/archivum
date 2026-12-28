import importlib.util
import json
from pathlib import Path

from archivum_v2.memory import Memory

spec = importlib.util.spec_from_file_location("eval_memory", Path(__file__).parent.parent / "scripts" / "eval_memory.py")
eval_memory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_memory)

# Scripted results that must not get worse. Raise a goal's number in the change that improves it.
EXPECTED = {1: 5, 2: 0, 3: 0, 4: 0}


def test_guards_hold_and_no_goal_gets_worse(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    eval_memory.synthetic.fill(memory, facts=400, extra_entities=20, summaries=False)
    rows, failed = eval_memory.evaluate(memory, json.loads(eval_memory.CASES.read_text()))
    assert not failed
    broken = [(row["case"], row["check"], row["seen"]) for row in rows if row["goal"] == "guard" and row["counted"] and not row["passed"]]
    assert not broken
    totals = eval_memory.totals(rows)
    assert {goal: totals[goal][0] for goal in EXPECTED} == EXPECTED


def test_a_check_for_a_replaced_fact_needs_the_fact_to_have_existed(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    assert not eval_memory.run_check(memory, {"replaced": "tea"})[0]
    memory.apply(memory.capture("test", "a", "synthetic"), [{"text": "The owner drinks tea", "topic": "owner:drink"}])
    assert not eval_memory.run_check(memory, {"replaced": "tea"})[0]
    memory.correct(memory.recall("tea")[0]["id"], "The owner drinks coffee")
    assert eval_memory.run_check(memory, {"replaced": "tea"})[0]
    assert eval_memory.run_check(memory, {"history": "tea"})[0]
    assert not eval_memory.run_check(memory, {"current": "tea"})[0]
