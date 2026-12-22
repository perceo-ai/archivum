"""Measure recall quality on a set of questions with known answers.

Run it on a copy of the production database, never the live file (opening it adds indexes):

    python scripts/eval_recall.py brain-copy.sqlite questions.json

Questions are about the owner's own memory, so the real set stays with the database (on
perceo-control, /opt/perceo/archivum-v2/eval/questions.json), never in this public repository.
docs/v2/eval/questions.example.json shows the format: `expected` lists fact ids that answer the
question; `since`/`until` are optional ISO dates.

Modes: `legacy` (word counting, as before the upgrade), `keyword` (BM25) and, when
ARCHIVUM_EMBED_MODEL and ARCHIVUM_LLM_BASE_URL are set, `hybrid`. Each question's expected
fact ids are followed forward through supersession, so corrections do not count as misses.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from archivum_v2.api import embed_pending  # noqa: E402
from archivum_v2.memory import Memory  # noqa: E402
from archivum_v2.search import Embedder  # noqa: E402


def resolve_current(memory, fact_id):
    """The current fact that `fact_id` became, following `supersedes` forward; None if unknown."""
    with memory.connect() as database:
        if not database.execute("SELECT 1 FROM facts WHERE id = ?", (fact_id,)).fetchone():
            return None
        seen = set()
        while fact_id not in seen:
            seen.add(fact_id)
            successor = database.execute("SELECT id FROM facts WHERE supersedes = ? ORDER BY recorded_at DESC LIMIT 1", (fact_id,)).fetchone()
            if not successor:
                return fact_id
            fact_id = successor[0]
        return fact_id


def evaluate(memory, questions, modes=("legacy", "keyword", "hybrid"), k=10):
    """Per mode: each question's rank of its first expected fact in the top k (None if absent), recall@k and MRR."""
    report = {}
    for mode in modes:
        rows, fell_back = [], 0
        for question in questions:
            expected = {resolve_current(memory, fact_id) for fact_id in question["expected"]} - {None}
            if mode == "legacy":
                results = memory.recall_legacy(question["question"], k)
            else:
                results = memory.recall(question["question"], k, since=question.get("since"), until=question.get("until"), mode=mode)
                fell_back += mode == "hybrid" and memory.last_recall_mode != "hybrid"
            ranked = [fact["id"] for fact in results]
            rank = next((position for position, fact_id in enumerate(ranked, start=1) if fact_id in expected), None)
            rows.append({"question": question["question"], "rank": rank})
        hits = [row["rank"] for row in rows if row["rank"]]
        report[mode] = {
            "recall_at_k": len(hits) / len(rows) if rows else 0.0,
            "mrr": sum(1 / rank for rank in hits) / len(rows) if rows else 0.0,
            "fell_back": fell_back,
            "questions": rows,
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database")
    parser.add_argument("questions")
    parser.add_argument("-k", type=int, default=10)
    args = parser.parse_args()
    memory = Memory(args.database)
    modes = ["legacy", "keyword"]
    if os.environ.get("ARCHIVUM_EMBED_MODEL"):
        embedder = Embedder(os.environ.get("ARCHIVUM_LLM_BASE_URL", ""), os.environ.get("ARCHIVUM_LLM_API_KEY", ""),
                            os.environ["ARCHIVUM_EMBED_MODEL"], timeout=5.0)
        memory.attach_embedder(embedder)
        embed_pending(memory, embedder)
        modes.append("hybrid")
    report = evaluate(memory, json.loads(Path(args.questions).read_text()), modes, args.k)
    for mode, result in report.items():
        print(f"{mode:8} recall@{args.k} {result['recall_at_k']:.2f}  MRR {result['mrr']:.3f}  fell back {result['fell_back']}")
    for index, question in enumerate(report[modes[0]]["questions"]):
        ranks = "  ".join(f"{mode}={report[mode]['questions'][index]['rank'] or '-'}" for mode in modes)
        print(f"  {ranks}  {question['question']}")


if __name__ == "__main__":
    main()
