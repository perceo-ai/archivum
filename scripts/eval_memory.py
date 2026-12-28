"""Check what memory keeps, replaces and returns, on invented sessions with known answers.

    python scripts/eval_memory.py              # scripted model replies, keyword recall; needs no model
    python scripts/eval_memory.py --live --goals 2,3 --seconds 300

With --live the configured model and embedder are used, one request at a time. A busy local model can
need 40 seconds for each session, so choose goals or cases and a time limit: later cases are then left out.

The sessions in docs/v2/eval/memory_cases.json pass through the real capture, extraction, storage,
recall and brief code into a throwaway database that also holds unrelated invented facts. A case
belongs to a `goal` (1 current facts, 2 decisions, 3 status updates, 4 briefs and empty answers) or
is a `guard`: something that works and must keep working.

Scripted replies are what a model could plausibly return, including wrong ones. They test the code
around the model, so checks on the model's own wording are only counted with --live.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import synthetic  # noqa: E402
from archivum_v2.api import brief_text, embed_pending, process_pending  # noqa: E402
from archivum_v2.extraction import Extractor, parse_extra_body  # noqa: E402
from archivum_v2.memory import Memory  # noqa: E402
from archivum_v2.search import Embedder  # noqa: E402

CASES = ROOT / "docs" / "v2" / "eval" / "memory_cases.json"
WORDING = ("fact", "no_fact")  # checks on what the model wrote


def matches(pattern, text):
    return re.search(pattern, text, re.IGNORECASE | re.DOTALL) is not None


def session_text(session):
    stamp = f"[{session['at']}] " if session["at"] else ""
    return "\n".join(f"{stamp}{role}: {text}" for role, text in session["turns"])


def scripted(reply):
    """An extractor that returns `reply`; like the real one it can only replace facts it was shown."""
    def extract(text, candidates):
        facts = []
        for fact in reply:
            fact = dict(fact)
            pattern = fact.pop("replaces", None)
            fact["supersedes"] = next((c["id"] for c in candidates if pattern and matches(pattern, c["text"])), None)
            facts.append(fact)
        return facts
    return extract


class Timed:
    """The live extractor, counting requests, seconds and characters sent."""

    def __init__(self, extract):
        self.extract, self.seconds, self.characters = extract, [], 0

    def __call__(self, text, candidates):
        started = time.monotonic()
        try:
            return self.extract(text, candidates)
        finally:
            self.seconds.append(time.monotonic() - started)
            self.characters += len(text) + sum(len(c["text"]) for c in candidates)


def load(memory, cases, live=None, deadline=None):
    """Store the cases' sessions in order. Returns the cases that were stored and the sources that failed."""
    stored = []
    for case in cases:
        if deadline and time.monotonic() > deadline:
            break
        for number, session in enumerate(case["sessions"]):
            store(memory, f"{case['name']}/{number}", session, live)
        stored.append(case)
    return stored, [source["external_id"] for source in memory.pending()]


def store(memory, name, session, live=None):
    if "correct" in session:
        found = [fact for fact in memory.recall(limit=100) if matches(session["correct"], fact["text"])]
        if found:
            memory.correct(found[0]["id"], session["text"])
        return
    memory.capture("claude", name, session_text(session))
    process_pending(memory, live if live and not session.get("scripted") else scripted(session["reply"]))


def run_check(memory, check):
    """(passed, what was seen)"""
    if "recall" in check:
        texts = [fact["text"] for fact in memory.recall(check["recall"], 10)]
        if check.get("empty"):
            return not texts, f"{len(texts)} facts"
        return bool(texts) and matches(check["first"], texts[0]), texts[0] if texts else "nothing"
    if "brief" in check:
        lines = [line for line in brief_text(memory, repo=check["brief"]).splitlines() if line.startswith("- ")]
        count = sum(matches(check["matching"], line) for line in lines)
        return count <= check["at_most"], f"{count} of {len(lines)} lines"
    everything = memory.history()
    replaced = {fact["supersedes"] for fact in everything}
    current = [fact["text"] for fact in everything if fact["id"] not in replaced]
    past = [fact["text"] for fact in everything if fact["id"] in replaced]
    if "history" in check:
        return any(matches(check["history"], text) for text in current + past), ""
    if "replaced" in check:  # and it was there to be replaced
        left = [text for text in current if matches(check["replaced"], text)]
        return not left and any(matches(check["replaced"], text) for text in past), left[0] if left else "never stored" if not past else ""
    if "no_fact" in check:
        left = [text for text in current if matches(check["no_fact"], text)]
        return not left, left[0] if left else ""
    pattern = check.get("current") or check["fact"]
    return any(matches(pattern, text) for text in current), ""


def evaluate(memory, cases, live=None, deadline=None):
    cases, failed = load(memory, cases, live, deadline)
    if memory.embedder:
        embed_pending(memory, memory.embedder)
    rows = []
    for case in cases:
        for check in case["checks"]:
            wording = any(name in check for name in WORDING) or check.get("model", False)
            passed, seen = run_check(memory, check)
            rows.append({"case": case["name"], "goal": case["goal"], "check": check, "passed": passed, "seen": seen,
                         "counted": bool(live) or not wording})
    return rows, failed


def totals(rows):
    """goal -> (passed, counted)"""
    result = {}
    for row in rows:
        passed, counted = result.get(row["goal"], (0, 0))
        result[row["goal"]] = (passed + (row["counted"] and row["passed"]), counted + row["counted"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="use ARCHIVUM_LLM_* and ARCHIVUM_EMBED_MODEL")
    parser.add_argument("--goals", help="only these, such as 1,guard")
    parser.add_argument("--case", help="only cases whose name contains this")
    parser.add_argument("--seconds", type=float, help="start no further case after this long")
    parser.add_argument("--filler", type=int, default=400, help="unrelated facts to add")
    parser.add_argument("--verbose", action="store_true", help="also show what each failed check saw")
    args = parser.parse_args()
    cases, live = json.loads(CASES.read_text()), None
    if args.goals:
        cases = [case for case in cases if str(case["goal"]) in args.goals.split(",")]
    if args.case:
        cases = [case for case in cases if args.case in case["name"]]
    deadline = time.monotonic() + args.seconds if args.seconds else None
    with tempfile.TemporaryDirectory() as folder:
        memory = Memory(Path(folder) / "eval.sqlite")
        synthetic.fill(memory, facts=args.filler, extra_entities=20, summaries=False)
        if args.live:
            url, key = os.environ["ARCHIVUM_LLM_BASE_URL"], os.environ["ARCHIVUM_LLM_API_KEY"]
            live = Timed(Extractor(url, key, os.environ["ARCHIVUM_LLM_MODEL"], parse_extra_body(os.environ.get("ARCHIVUM_LLM_EXTRA_BODY"))))
            memory.attach_embedder(Embedder(url, key, os.environ["ARCHIVUM_EMBED_MODEL"], timeout=5.0))
        rows, failed = evaluate(memory, cases, live, deadline)
        mode = memory.last_recall_mode
    for row in rows:
        kind = next(name for name in ("recall", "brief", "replaced", "history", "current", "fact", "no_fact") if name in row["check"])
        state = "pass" if row["passed"] else "FAIL"
        print(f"{state if row['counted'] else '  - '}  goal {row['goal']}  {row['case']}: {kind} {row['check'][kind]}")
        if args.verbose and row["counted"] and not row["passed"]:
            print(f"        saw: {row['seen']}")
    print(f"\n{'live model' if live else 'scripted replies'}, {mode} recall, {args.filler} other facts")
    for goal, (passed, counted) in totals(rows).items():
        print(f"  goal {goal}: {passed}/{counted}")
    if live and live.seconds:
        print(f"  {len(live.seconds)} model requests, {sum(live.seconds):.0f} s, slowest {max(live.seconds):.1f} s, {live.characters} characters of text and facts")
    left_out = len(cases) - len({row["case"] for row in rows})
    if left_out:
        print(f"  cases left out by the time limit: {left_out}")
    if failed:
        print(f"  sources not processed: {len(failed)}")


if __name__ == "__main__":
    main()
