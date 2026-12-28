"""Deliberately wrong versions of the replacement rules. Each must fail at least one must-not-break check."""
import re

import pytest

from archivum_v2 import memory as memory_module
from archivum_v2 import replacing
from archivum_v2.search import COMMON, newer_look_alikes, words
from test_eval_memory import CASES, eval_memory, template  # noqa: F401

later, times = replacing.is_later, memory_module.session_times
Memory, Scripted = memory_module.Memory, eval_memory.Scripted
said_later, original_apply = Memory._said_later, Memory.apply


def swap_said(when):
    """`_said_later` with some of its answers changed."""
    return staticmethod(lambda *args: when(said_later(*args)))


def reads_problems_as_facts(self, source_id, facts, *args, **options):
    return original_apply(self, source_id, [{**fact, "kind": "fact"} for fact in facts], *args, **options)


def only_within(same_topic):
    """Asks again only about replacements within one topic, or only about those across topics."""
    class Trusting(Scripted):
        def confirm(self, pairs):
            across = {fact["text"] for fact in self.reply if "replaces" in fact and self.topics.get(fact["replaces"]) != fact["topic"]}
            answers = super().confirm(pairs)
            return [answer or ("Not asked." if (new in across) == same_topic else None) for answer, new in zip(answers, (pair["new"] for pair in pairs))]

        def __call__(self, text, candidates):
            self.topics = {fact["replaces"]: next((c["topic"] for c in candidates if eval_memory.matches(fact["replaces"], c["text"])), None)
                           for fact in self.reply if "replaces" in fact}
            return super().__call__(text, candidates)
    return Trusting


class Believes(Scripted):
    def confirm(self, pairs):
        return ["Whatever."] * len(pairs)


def owner_sessions(database, *args):
    """Treats an owner's correction like a session without a time."""
    class NoOwner:
        def execute(self, sql, values):
            return database.execute(sql.replace("s.agent, s.text", "'x' AS agent, s.text"), values)
    return said_later(NoOwner(), *args)


def moves_every_newer_fact_up(query, facts):
    asked, said = words(query) - COMMON, {fact["id"]: words(fact["text"]) - COMMON for fact in facts}
    newer, ordered = newer_look_alikes(facts, said), []
    for fact in facts:
        ordered.insert(next((index for index, other in enumerate(ordered)
                             if fact["id"] in newer[other["id"]] and asked & said[other["id"]] <= said[fact["id"]]), len(ordered)), fact)
    return ordered


MISTAKES = {
    "believes every proposal": [(eval_memory, "Scripted", Believes)],
    "asks only within a topic": [(eval_memory, "Scripted", only_within(True))],
    "asks only across topics": [(eval_memory, "Scripted", only_within(False))],
    "uses arrival order": [(Memory, "_said_later", swap_said(lambda said: True)), (memory_module, "happened_order", lambda new, old: 1)],
    "ignores dates across topics": [(memory_module, "is_later", lambda happened, said, same: later(happened, said, same) if same else True)],
    "ignores dates within a topic": [(memory_module, "is_later", lambda happened, said, same: True if same else later(happened, said, same))],
    "takes a missing time as newer": [(Memory, "_said_later", swap_said(lambda said: True if said is None else said))],
    "takes an equal time as newer": [(memory_module, "session_times", lambda *args: (lambda found: found and (found[0].replace(second=59) if len(args) > 1 else found[0], found[1]))(times(*args)))],
    "compares only days": [(Memory, "_said_later", swap_said(lambda said: None)), (memory_module, "is_later", lambda happened, said, same: happened in (0, 1))],
    "forgets when a correction was made": [(Memory, "_said_later", staticmethod(owner_sessions))],
    "moves every newer look-alike up": [(memory_module, "prefer_newer", moves_every_newer_fact_up)],
    "replaces saved problems": [(Memory, "apply", reads_problems_as_facts)],
}


def guards(rows):
    # The cases that failed before this change but are about keeping true facts count here too.
    kept = re.compile(r"\| current ")
    return {row["name"] for row in rows if row["counted"] and row["passed"] and (row["goal"] == "guard" or kept.search(row["name"]))}


@pytest.fixture(scope="module")
def right(template, tmp_path_factory):  # noqa: F811
    rows, failed, _ = eval_memory.evaluate(template, tmp_path_factory.mktemp("right"), CASES)
    assert not failed
    return guards(rows)


@pytest.mark.parametrize("name", MISTAKES)
def test_a_wrong_version_fails(name, right, template, tmp_path, monkeypatch, record_property):  # noqa: F811
    for target, attribute, wrong in MISTAKES[name]:
        monkeypatch.setattr(target, attribute, wrong)
    rows, failed, _ = eval_memory.evaluate(template, tmp_path, CASES)
    lost = sorted(right - guards(rows))
    print(f"{name}: {len(lost)} lost: " + "; ".join(lost))
    assert not failed and lost
