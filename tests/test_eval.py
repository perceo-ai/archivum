import importlib.util
from pathlib import Path

import pytest

from archivum_v2.memory import Memory

spec = importlib.util.spec_from_file_location("eval_recall", Path(__file__).parent.parent / "scripts" / "eval_recall.py")
eval_recall = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_recall)


def store(memory, source_name, *items):
    source = memory.capture("test", source_name, "synthetic")
    memory.apply(source, [dict(item) for item in items])
    return {fact["text"]: fact["id"] for fact in memory.history()}


def test_expected_ids_follow_supersession(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    seattle = store(memory, "a", {"text": "Lives in Seattle", "topic": "owner:home-city", "occurred_at": "2025-01-01"})["Lives in Seattle"]
    portland = store(memory, "b", {"text": "Lives in Portland", "topic": "owner:home-city", "occurred_at": "2026-01-01", "supersedes": seattle})["Lives in Portland"]
    assert eval_recall.resolve_current(memory, seattle) == portland
    denver = memory.correct(portland, "Lives in Denver")
    assert eval_recall.resolve_current(memory, seattle) == denver
    assert eval_recall.resolve_current(memory, denver) == denver
    assert eval_recall.resolve_current(memory, "missing") is None


def test_metrics_on_a_tiny_fixture(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    ids = store(memory, "a",
                {"text": "The owner drinks espresso", "topic": "owner:drink"},
                {"text": "Archivum deploys with rsync", "topic": "project:archivum:deploy"},
                {"text": "Hexera deploys with Docker", "topic": "project:hexera:deploy"})
    questions = [
        {"question": "espresso", "expected": [ids["The owner drinks espresso"]]},
        {"question": "how does hexera deploy", "expected": [ids["Hexera deploys with Docker"]]},
        {"question": "favourite tea", "expected": [ids["The owner drinks espresso"]]},
    ]
    report = eval_recall.evaluate(memory, questions, modes=("keyword",), k=10)["keyword"]
    assert [item["rank"] for item in report["questions"]] == [1, 1, None]
    assert report["recall_at_k"] == pytest.approx(2 / 3)
    assert report["mrr"] == pytest.approx(2 / 3)
    questions[1]["question"] = "deploys"  # both deploy facts match equally; hexera ranks second at best
    report = eval_recall.evaluate(memory, questions, modes=("keyword", "legacy"), k=1)
    assert report["keyword"]["questions"][2]["rank"] is None
    assert set(report) == {"keyword", "legacy"}
    assert all(0 <= report[mode]["mrr"] <= 1 for mode in report)
