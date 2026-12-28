import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("eval_memory", Path(__file__).parent.parent / "scripts" / "eval_memory.py")
eval_memory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_memory)

CASES = json.loads(eval_memory.CASES.read_text())
# After a change that improves a goal: python scripts/eval_memory.py --passing > tests/eval_memory_passing.txt
PASSING = Path(__file__).with_name("eval_memory_passing.txt")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return eval_memory.new_template(tmp_path_factory.mktemp("template"))


def test_exactly_the_listed_checks_pass(template, tmp_path):
    rows, failed, left_out = eval_memory.evaluate(template, tmp_path, CASES)
    assert not failed and not left_out
    names = [row["name"] for row in rows]
    assert len(names) == len(set(names))
    assert {row["name"] for row in rows if row["counted"] and row["passed"]} == set(PASSING.read_text().splitlines())
    assert not [row["name"] for row in rows if row["goal"] == "guard" and row["counted"] and not row["passed"]]


def test_a_model_that_stores_nothing_passes_nothing(template, tmp_path):
    """Unrelated facts must not satisfy a check either. Only the questions without an answer may pass."""
    cases = [case for case in CASES if not any(session.get("scripted") for session in case["sessions"]) and case["name"] != "nothing fits"]
    rows, failed, _ = eval_memory.evaluate(template, tmp_path, cases, live=lambda text, candidates: [])
    assert not failed and len(rows) > 50
    assert [row["name"] for row in rows if row["passed"]] == []


def test_a_model_that_fails_is_counted_nowhere(template, tmp_path):
    def broken(text, candidates):
        raise ValueError("no reply")
    cases = [case for case in CASES if case["goal"] in (2, 3)]
    rows, failed, _ = eval_memory.evaluate(template, tmp_path, cases, live=broken)
    assert rows == [] and set(failed) == {case["name"] for case in cases}


def test_the_confirmation_answers_include_a_wrong_yes_and_an_unsure():
    answers = {(case["goal"], fact["confirm"]) for case in CASES for session in case["sessions"] for fact in session.get("reply", []) if "confirm" in fact}
    assert {("guard", "yes"), ("guard", "unsure"), (1, "yes"), (1, "unsure")} <= answers
    reply = [{"text": "sure", "confirm": "yes"}, {"text": "not sure", "confirm": "unsure"}]
    assert eval_memory.Scripted(reply).confirm([{"old": "old", "new": "sure"}, {"old": "old", "new": "not sure"}]) == ["Scripted yes.", None]


def test_a_check_for_a_replaced_fact_needs_the_fact_to_have_existed(tmp_path):
    memory = eval_memory.Memory(tmp_path / "brain.sqlite")
    assert not eval_memory.run_check(memory, {"replaced": "tea"})[0]
    memory.apply(memory.capture("test", "a", "synthetic"), [{"text": "The owner drinks tea", "topic": "owner:drink"}])
    assert not eval_memory.run_check(memory, {"replaced": "tea"})[0]
    memory.correct(memory.recall("tea")[0]["id"], "The owner drinks coffee")
    assert eval_memory.run_check(memory, {"replaced": "tea"})[0]
    assert eval_memory.run_check(memory, {"history": "tea"})[0]
    assert not eval_memory.run_check(memory, {"current": "tea"})[0]


@pytest.mark.parametrize("answer, passed", [
    (lambda pair: pair["replaces"], True),
    (lambda pair: False, False),  # never replaces anything: safe, but useless
    (lambda pair: True, False),
    (lambda pair: pair["replaces"] or pair["old"].startswith("The owner drinks tea"), False),  # one true fact lost
    (lambda pair: 1 / 0, False),
])
def test_the_pair_check_needs_no_lost_fact_and_most_real_changes(answer, passed):
    known = {(pair["old"], pair["new"]): pair for pair in json.loads(eval_memory.PAIRS.read_text())}

    class Live:
        checks = []

        def confirm(self, pairs):
            return ["Because." if answer(known[pair["old"], pair["new"]]) else None for pair in pairs]
    assert eval_memory.judge_pairs(Live(), 4) is passed
