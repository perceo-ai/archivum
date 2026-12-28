"""Whether the model is shown the fact that a long conversation changes."""
import json
import random

import pytest

from archivum_v2.search import passages, related
from test_eval_memory import CASES, eval_memory, template  # noqa: F401

TALK = [
    "I looked at {a} first. The failing part is how it reads {b}, so I am changing the parser and will run the checks again before I touch anything else.",
    "Can you explain why {a} needs {b} at all? I would rather keep it small.",
    "The error comes from a missing import. After adding it, the page loads and the list shows all rows in the right order.",
    "I searched for every caller and found three. Two of them pass the wrong argument, and the third one is dead code that can be removed.",
    "ok do that",
    "The review found two small issues: a variable name that hides another one, and a comment that no longer matches the code. Both are corrected.",
]


def surrounded(text, size, pick):
    names = [name.replace("-", " ") for name in eval_memory.synthetic.PROJECTS + eval_memory.synthetic.TOOLS]
    lines = []
    while sum(map(len, lines)) < size:
        lines.append("[2026-01-01T00:00:00Z] assistant: " + pick.choice(TALK).format(a=pick.choice(names), b=pick.choice(names)))
    middle = len(lines) // 2
    return "\n".join([*lines[:middle], text, *lines[middle:]])


@pytest.mark.parametrize("size", [2000, 19000])
def test_the_changed_fact_is_shown_from_a_long_conversation(size, template, tmp_path):  # noqa: F811
    pick, missed, asked = random.Random(1), [], 0
    for number, case in enumerate(json.loads(json.dumps(CASES))):
        if not any("replaces" in fact for session in case["sessions"] for fact in session.get("reply", [])):
            continue
        path = tmp_path / f"{number}.sqlite"
        template.backup(path)
        memory = eval_memory.Memory(path)
        for step, session in enumerate(case["sessions"]):
            for fact in session.get("reply", []):
                if "replaces" in fact:
                    asked += 1
                    shown = memory.candidates(surrounded(eval_memory.session_text(session), size, pick))
                    assert len(shown) == 60
                    if not any(eval_memory.matches(fact["replaces"], candidate["text"]) for candidate in shown):
                        missed.append(case["name"])
            eval_memory.store(memory, f"case/{step}", session)
    assert asked > 30 and len(missed) <= 1, missed


def test_passages_drop_headers_and_split_long_messages():
    assert passages("[2026-01-01T00:00:00Z] user: hello there\n\nuser: hello there\nplain") == ["hello there", "plain"]
    long = passages("assistant: " + "word " * 300)
    assert len(long) == 1 or all(len(part) <= 400 for part in long)
    assert "".join(passages("x" * 1000)) == "x" * 1000 or passages("x" * 1000) == ["x" * 400, "x" * 200]


def test_each_passage_proposes_before_any_proposes_twice_and_unrelated_texts_come_last():
    texts = ["the lamp is green", "the lamp is tall", "the boat is blue", "nothing alike"]
    order = related(["which lamp is green", "a blue boat"], texts, 4)
    assert set(order[:2]) == {0, 2} and order[2:] == [1, 3]
    assert related([], texts, 2) == [0, 1]


def dense(seed, known=0.2):
    """(facts to store, one long conversation): thirty messages each change one of the facts, and the share `known` of the others repeats known ones."""
    pick, names = random.Random(seed), eval_memory.synthetic
    spaced, changes = names.spaced, []
    for number, (project, prop) in enumerate((project, prop) for project in names.PROJECTS for prop in ("archive", "photo folder", "error log")):
        old, new = names.MACHINES[number % 4], names.MACHINES[(number + 1) % 4]
        changes.append((f"The {prop} of {spaced(project)} is kept on {old} in a folder that only the owner can open",
                        f"done, {spaced(project)} has its {prop} on {new} from today"))
    lines = [message for _, message in changes]
    while sum(map(len, lines)) < 17000:
        a, b = (spaced(name) for name in pick.sample(names.PROJECTS + names.TOOLS + names.PEOPLE, 2))
        line = pick.choice(TALK).format(a=a, b=b)
        if pick.random() < known:
            line = "As we said, " + pick.choice(names.STATEMENTS).format(name=a, other=b, prop=pick.choice(names.PROPERTIES))
        lines.insert(pick.randint(0, len(lines)), line)
    return [old for old, _ in changes], "\n".join(f"[2026-01-01T00:00:00Z] user: {line}" for line in lines)


def test_most_changed_facts_are_shown_from_a_dense_conversation(template, tmp_path):  # noqa: F811
    path = tmp_path / "dense.sqlite"
    template.backup(path)
    memory = eval_memory.Memory(path)
    needed = dense(0)[0]
    memory.apply(memory.capture("claude", "stored", "user: x"), [{"text": text} for text in needed])
    shown = sum(len(set(needed) & {fact["text"] for fact in memory.candidates(dense(seed)[1])}) for seed in range(5))
    assert shown >= 0.75 * 5 * len(needed), f"{shown} of {5 * len(needed)}"
