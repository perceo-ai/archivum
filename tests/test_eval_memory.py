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


PAIRS = json.loads(eval_memory.PAIRS.read_text())
CHANGES = sum(pair["replaces"] for pair in PAIRS)


class Answers:
    """Answers each pair with `answer(pair)`; requests for which `fails(number)` is true raise."""

    def __init__(self, answer, fails=lambda number: False):
        self.answer, self.fails, self.checks = answer, fails, []

    def confirm(self, pairs):
        self.checks.append(1.0)
        if self.fails(len(self.checks)):
            raise TimeoutError
        known = {(pair["old"], pair["new"]): pair for pair in PAIRS}
        return [{True: "Because.", False: "", None: None}[self.answer(known[pair["old"], pair["new"]])] for pair in pairs]


def right(pair):
    return pair["replaces"]


def misses(count):
    missed = [pair["old"] for pair in PAIRS if pair["replaces"]][:count]
    return lambda pair: pair["replaces"] and pair["old"] not in missed


@pytest.mark.parametrize("answer, passed", [
    (right, True),
    (lambda pair: False, False),  # never replaces anything: safe, but useless
    (lambda pair: True, False),
    (lambda pair: pair["replaces"] or pair["old"].startswith("The owner drinks tea"), False),  # one true fact lost
    (lambda pair: None if pair["old"].startswith("The owner drinks tea") else pair["replaces"], False),  # one true fact never judged
    (lambda pair: pair["replaces"] and len(pair["new"]) < 100, False),  # refuses every long new fact
    (misses(CHANGES // 4), True),
    (misses(CHANGES // 4 + 1), False),
])
@pytest.mark.parametrize("size", [2, 4, 10])
def test_the_pair_check_needs_every_true_fact_judged_and_kept_and_most_real_changes(answer, passed, size):
    assert eval_memory.judge_pairs(Answers(answer), size) is passed


def test_the_pair_check_asks_failed_requests_again(capsys):
    assert eval_memory.judge_pairs(Answers(right, lambda number: number <= 6), 4) is True
    assert "6 failed" in capsys.readouterr().out
    assert eval_memory.judge_pairs(Answers(right, lambda number: True), 4) is False


def test_the_pair_check_asks_again_only_about_pairs_without_an_answer(capsys):
    first = Answers(lambda pair: None if len(first.checks) == 1 else pair["replaces"])
    assert eval_memory.judge_pairs(first, 4) is True
    asked = sum(not eval_memory.may_be_past(pair["new"], pair["new_date"]) for pair in PAIRS)
    assert len(first.checks) == -(-asked // 4) + 1  # one request for the four pairs that had no answer
    assert "approved: Paper Kite version 3.4.0" in capsys.readouterr().out  # every approval is shown with its reason


def test_held_back_pairs_are_not_asked_about_while_tuning():
    asked = []
    judge = Answers(lambda pair: asked.append(pair) or pair["replaces"])
    assert eval_memory.judge_pairs(judge, 4, tuning=True) is True
    assert asked and not any(pair.get("held_back") for pair in asked)
    eval_memory.judge_pairs(judge, 4)
    assert any(pair.get("held_back") for pair in asked)


def test_the_pair_check_does_not_ask_what_the_server_refuses(capsys):
    asked = []
    assert eval_memory.judge_pairs(Answers(lambda pair: asked.append(pair) or pair["replaces"]), 4) is True
    undated = [pair["new"] for pair in asked if not pair["new_date"]]
    assert undated and all("now" in text for text in undated)
    assert "6 refused without asking, 0 of them real changes" in capsys.readouterr().out


class Two:
    """Approves the real changes and one fact with a rule; then finds that rule, and something in one real change."""
    known = {(pair["old"], pair["new"]): pair for pair in PAIRS}
    rule = next(pair for pair in PAIRS if "left" in pair)
    change = next(pair for pair in PAIRS if pair["replaces"])

    def approved(self, pairs):
        return ["Yes." if self.known[pair["old"], pair["new"]]["replaces"] or pair["old"] == self.rule["old"] else "" for pair in pairs]

    def lost(self, pairs):
        return [[self.rule["left"]] if pair["old"] == self.rule["old"] else ["version"] if pair["old"] == self.change["old"] else [] for pair in pairs]

    def confirm(self, pairs):
        return [reason if reason and not lost else "" for reason, lost in zip(self.approved(pairs), self.lost(pairs))]


def test_the_pair_check_shows_what_the_second_question_stopped(capsys):
    assert eval_memory.judge_pairs(eval_memory.Timed(Two()), 4) is True
    shown = capsys.readouterr().out
    assert f"the first question approved {CHANGES + 1}, the second stopped 2 of them: 1 true facts saved, 1 real changes missed" in shown
    assert f"saved by the second question: {Two.rule['old']}" in shown and f"lost: ['{Two.rule['left']}']" in shown


def test_the_second_question_alone_is_asked_only_where_it_decides():
    asked = []
    judge = Answers(lambda pair: asked.append(pair) or pair["replaces"])
    assert eval_memory.judge_pairs(judge, 4, second=True) is True
    assert asked and all(pair["replaces"] or pair["left"] in pair["old"] for pair in asked)
    assert len(asked) < sum(not eval_memory.may_be_past(pair["new"], pair["new_date"]) for pair in PAIRS)


def test_labels_and_the_owners_words_are_measured(template, tmp_path):
    """A stand-in for the model: it labels, sees the writers of a mixed text, and quotes the owner once."""
    class Model:
        quotes, shown = True, None

        def with_writers(self, shown):
            other = Model()
            other.shown = shown
            return other

        def __call__(self, text, candidates):
            assert "Willow (not the owner): " in self.shown
            return [{"text": "The owner wants tea at four.", "label": "rule", "quote": "tea at four"}, {"text": "The owner wants no pushes.", "label": "state"}]
    cases = [{"name": "mixed", "goal": 2, "sessions": [{"at": "2026-08-01T10:00:00Z", "turns": [
        ["user", "From Willow (agent manager). No pushes."], ["assistant", "Yes."], ["user", "i want tea at four"]], "reply": []}],
        "checks": [{"label": "tea at four", "accepted": ["rule"]}, {"label": "no pushes", "accepted": ["rule"]}, {"fact": "^According to .*Willow.*no pushes"}, {"fact": "^The owner wants tea"}]}]
    live = eval_memory.Timed(Model())
    saved = []
    rows, failed, _ = eval_memory.evaluate(template, tmp_path, cases, live=live, save=saved.append)
    assert not failed and [row["passed"] for row in rows] == [True, False, True, True] and len(live.seconds) == 1
    assert saved[0]["model"][0][1]["text"] == "The owner wants no pushes." and len(saved[0]["seconds"]) == 1
    assert {(fact["text"].startswith("According to"), fact["label"]) for fact in saved[0]["stored"]} == {(False, "rule"), (True, "state")}
