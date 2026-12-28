"""Check what memory keeps, replaces and returns, on invented sessions with known answers.

    python scripts/eval_memory.py              # scripted model replies, keyword recall; needs no model
    python scripts/eval_memory.py --live --goals 2,3 --seconds 300

With --live the configured model and embedder are used, one request at a time. A busy local model can
need 40 seconds for each session, so choose goals or cases and a time limit: later cases are then left out.

The sessions in docs/v2/eval/memory_cases.json pass through the real capture, extraction, storage,
recall and brief code. Each case has its own throwaway database, which also holds unrelated invented
facts. A case belongs to a `goal` (1 current facts, 2 decisions, 3 status updates, 4 briefs and empty
answers) or is a `guard`: something that works and must keep working.

Scripted replies are what a model could plausibly return, including wrong ones. Where a reply `replaces`
an older fact, `confirm` is what the model says when asked again about just those two facts: "yes",
which is wrong in some cases so that the code has to refuse by itself, or "unsure".
Scripted replies test the code around the model, so checks on the model's own wording are only counted
with --live. A case whose session could not be processed is reported and counts nowhere.
"""
import argparse
import json
import logging
import math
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
from archivum_v2.replacing import may_be_past  # noqa: E402
from archivum_v2.search import Embedder  # noqa: E402

CASES = ROOT / "docs" / "v2" / "eval" / "memory_cases.json"
PAIRS = CASES.with_name("replacement_pairs.json")
KINDS = ("recall", "brief", "replaced", "history", "current", "fact", "no_fact", "label")
WORDING = ("fact", "no_fact")  # checks on what the model wrote


class NotProcessed(Exception):
    pass


def matches(pattern, text):
    return re.search(pattern, text, re.IGNORECASE | re.DOTALL) is not None


def session_text(session):
    stamp = f"[{session['at']}] " if session["at"] else ""
    return "\n".join(f"{stamp}{role}: {text}" for role, text in session["turns"])


class Scripted:
    """An extractor that returns `reply`. Like the real one it can only replace facts it was shown."""

    def __init__(self, reply):
        self.reply, self.linked = reply, 0

    def __call__(self, text, candidates):
        facts = []
        for fact in self.reply:
            fact = {name: value for name, value in fact.items() if name != "confirm"}
            pattern = fact.pop("replaces", None)
            fact["supersedes"] = next((c["id"] for c in candidates if pattern and matches(pattern, c["text"])), None)
            self.linked += fact["supersedes"] is not None
            facts.append(fact)
        return facts

    def confirm(self, pairs):
        """For pairs of `old` and `new` texts: why the new fact replaces the old, or None when unsure."""
        sure = {fact["text"] for fact in self.reply if fact.get("confirm") == "yes"}
        return ["Scripted yes." if pair["new"] in sure else None for pair in pairs]


class Timed:
    """The live extractor, counting requests, seconds and characters sent."""

    def __init__(self, extract):
        self.extract, self.seconds, self.checks, self.characters = extract, [], [], 0
        self.first_yes, self.named = set(), {}
        self.quotes, self.answers = getattr(extract, "quotes", False), []
        if hasattr(extract, "lost"):
            self.approve, self.find_lost = extract.approved, extract.lost
            extract.approved, extract.lost = self.approved, self.lost

    def with_writers(self, shown):
        """The same extractor for one text in which several people speak, counted here too."""
        extract = self.extract.with_writers(shown)

        def call(text, candidates):
            self.characters += len(shown) + sum(len(c["text"]) for c in candidates)
            return self.answered(extract, text, candidates)
        return call

    def approved(self, pairs):
        """What the first question approves, to see how much the second one stops."""
        reasons = self.approve(pairs)
        self.first_yes |= {(pair["old"], pair["new"]) for pair, reason in zip(pairs, reasons) if reason}
        return reasons

    def lost(self, pairs):
        found = self.find_lost(pairs)
        self.named.update({(pair["old"], pair["new"]): lost for pair, lost in zip(pairs, found)})
        return found

    def timed(self, log, call, *args):
        started = time.monotonic()
        try:
            return call(*args)
        finally:
            log.append(time.monotonic() - started)

    def __call__(self, text, candidates):
        self.characters += len(text) + sum(len(c["text"]) for c in candidates)
        return self.answered(self.extract, text, candidates)

    def answered(self, extract, text, candidates):
        facts = self.timed(self.seconds, extract, text, candidates)
        self.answers.append(json.loads(json.dumps(facts)))  # as the model gave them: later steps change these
        return facts

    def confirm(self, pairs):
        return self.timed(self.checks, self.extract.confirm, pairs)


def store(memory, name, session, live=None):
    if "correct" in session:
        found = [fact for fact in memory.recall(limit=100) if matches(session["correct"], fact["text"])]
        if found:
            memory.correct(found[0]["id"], session["text"])
        return
    extractor = live if live and not session.get("scripted") else Scripted(session.get("reply", []))
    memory.capture("claude", name, session_text(session))
    process_pending(memory, extractor)
    if memory.pending():
        raise NotProcessed(memory.pending()[0]["error"])
    wanted = sum("replaces" in fact for fact in session.get("reply", []))
    if isinstance(extractor, Scripted) and not live and extractor.linked != wanted:
        raise ValueError(f"{name} never proposed its replacement, so its checks would prove nothing")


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
        return count <= check["at_most"] and any(matches(check["contains"], line) for line in lines), f"{count} of {len(lines)} lines"
    everything = memory.history()
    replaced = {fact["supersedes"] for fact in everything}
    current = [fact["text"] for fact in everything if fact["id"] not in replaced]
    past = [fact["text"] for fact in everything if fact["id"] in replaced]
    if "history" in check:
        return any(matches(check["history"], text) for text in current + past), ""
    if "replaced" in check:  # and it was there to be replaced
        left = [text for text in current if matches(check["replaced"], text)]
        return not left and any(matches(check["replaced"], text) for text in past), left[0] if left else "never stored" if not past else ""
    if "no_fact" in check:  # and the session was not simply ignored
        left = [text for text in current if matches(check["no_fact"], text)]
        if left:
            return False, left[0]
        return any(fact["external_id"].startswith("case/") for fact in everything), "nothing stored from the session"
    if "label" in check:  # every current fact that matches has one of the accepted labels
        found = [fact for fact in everything if fact["id"] not in replaced and matches(check["label"], fact["text"])]
        labels = memory.labels(fact["id"] for fact in found)
        return bool(found) and all(labels.get(fact["id"]) in check["accepted"] for fact in found), ", ".join(f"{labels.get(fact['id'])}: {fact['text']}" for fact in found) or "no such fact"
    pattern = check.get("current") or check["fact"]
    return any(matches(pattern, text) for text in current), "no such fact"


def evaluate(template, folder, cases, live=None, seconds=None, save=None):
    """Run each case on its own copy of `template`. Returns a row for each check and the cases that failed or were left out."""
    rows, failed, left_out, started = [], {}, [], time.monotonic()
    for number, case in enumerate(cases):
        if seconds and time.monotonic() - started > seconds:
            left_out = [case["name"] for case in cases[number:]]
            break
        path = Path(folder) / f"case-{number}.sqlite"
        template.backup(path)
        memory = Memory(path)
        if template.embedder:
            memory.attach_embedder(template.embedder)
        try:
            for step, session in enumerate(case["sessions"]):
                store(memory, f"case/{step}", session, live)
        except NotProcessed as error:
            failed[case["name"]] = str(error)
        if save and live:
            facts = memory.history()
            past, labels = {fact["supersedes"] for fact in facts}, memory.labels(fact["id"] for fact in facts)
            save({"case": case["name"], "error": failed.get(case["name"]), "model": live.answers, "seconds": [round(taken, 1) for taken in live.seconds[-len(live.answers):]] if live.answers else [],
                  "stored": [{"text": fact["text"], "label": labels.get(fact["id"]), "topic": fact["topic"], "occurred_at": fact["occurred_at"],
                              "replaced": fact["id"] in past} for fact in facts if fact["external_id"].startswith("case/")]})
            live.answers = []
        if case["name"] in failed:
            continue
        if memory.embedder:
            embed_pending(memory, memory.embedder)
        for check in case.get("checks", []):
            kind = next(name for name in KINDS if name in check)
            passed, seen = run_check(memory, check)
            rows.append({"name": f"{case['goal']} | {case['name']} | {kind} {check[kind]}", "goal": case["goal"], "passed": passed, "seen": seen,
                         "mode": memory.last_recall_mode, "counted": bool(live) or not (kind in WORDING or check.get("model"))})
        path.unlink()
    return rows, failed, left_out


CHANGES_NEEDED = 0.75  # of the real changes: a model that never says yes is safe but useless
TRIES = 4  # for each pair, while requests fail or answers are missing


def judge_pairs(live, size, pause=0, tuning=False, second=False):
    """The model's answers on pairs of facts where it is known whether the new one replaces the old.
    True when it judged every fact that is still true, replaced none of them and found enough of the real changes.
    `size` is how many pairs one request asks about, `pause` the seconds between requests. `tuning` leaves out the
    pairs that are held back, which are only for the final runs. The server never asks about a fact that may describe
    an earlier time, so neither does this. `second` asks only what would be lost, about the changes and the pairs
    whose `left` gives the words of the old fact that still hold: the other pairs are the first question's task."""
    pairs = [pair for pair in json.loads(PAIRS.read_text()) if not (tuning and pair.get("held_back"))]
    if second:
        pairs = [pair for pair in pairs if pair["replaces"] or "left" in pair]
    refused = {number for number, pair in enumerate(pairs) if may_be_past(pair["new"], pair["new_date"])}
    reasons, failed = dict.fromkeys(refused, ""), 0
    for attempt in range(TRIES):
        waiting = [number for number in range(len(pairs)) if reasons.get(number) is None]
        for start in range(0, len(waiting), size):
            group = waiting[start:start + size]
            time.sleep(pause)
            try:
                answers = live.confirm([{name: pairs[number][name] for name in ("old", "old_date", "new", "new_date")} for number in group])
                reasons.update(zip(group, answers))
            except Exception as error:
                failed += 1
                print(f"request failed: {type(error).__name__}", flush=True)
    changes = {number for number, pair in enumerate(pairs) if pair["replaces"]}
    approved = {number for number, reason in reasons.items() if reason}
    unjudged = {number for number in range(len(pairs)) if reasons.get(number) is None}
    kept, lost, found = len(pairs) - len(changes), approved - changes, approved & changes
    needed = math.ceil(CHANGES_NEEDED * len(changes))
    passed = not lost and not unjudged - changes and len(found) >= needed
    print(f"{'PASS' if passed else 'FAIL'}: true facts wrongly replaced {len(lost)} of {kept} (none allowed), not judged {len(unjudged - changes)} (none allowed); "
          f"real changes found {len(found)} of {len(changes)} (at least {needed} needed), not judged {len(unjudged & changes)}; "
          f"{len(refused)} refused without asking, {len(refused & changes)} of them real changes")
    named = {number: getattr(live, "named", {}).get((pair["old"], pair["new"])) for number, pair in enumerate(pairs)}
    first_yes = {number for number, pair in enumerate(pairs) if (pair["old"], pair["new"]) in getattr(live, "first_yes", ())}
    stopped = first_yes - approved
    print(f"the first question approved {len(first_yes)}, the second stopped {len(stopped)} of them: "
          f"{len(stopped - changes)} true facts saved, {len(stopped & changes)} real changes missed")
    # An approval whose reason says that something still holds is a mistake no code can see, so all are printed.
    for name, numbers in (("wrongly replaced", lost), ("saved by the second question", stopped - changes), ("not judged", unjudged), ("missed", changes - approved - unjudged), ("approved", found)):
        for number in sorted(numbers):
            print(f"  {name}: {pairs[number]['old']} -> {pairs[number]['new']} ({reasons.get(number)}){f' lost: {named[number]}' if named[number] else ''}")
    print(f"{len(live.checks)} checks of up to {size} pairs, {failed} failed, seconds each: {' '.join(f'{seconds:.1f}' for seconds in live.checks)}", flush=True)
    return passed


def new_template(folder, filler=400):
    memory = Memory(Path(folder) / "template.sqlite")
    synthetic.fill(memory, facts=filler, extra_entities=20, summaries=False)
    with memory.connect() as database:  # facts are dated by when they were said: the filler is older than every case
        database.execute("UPDATE facts SET recorded_at = datetime(recorded_at, '-5 years') || '+00:00'")
    return memory


def totals(rows):
    """goal -> (passed, counted)"""
    result = {}
    for row in rows:
        passed, counted = result.get(row["goal"], (0, 0))
        result[row["goal"]] = (passed + (row["counted"] and row["passed"]), counted + row["counted"])
    return dict(sorted(result.items(), key=lambda item: str(item[0])))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="use ARCHIVUM_LLM_* and ARCHIVUM_EMBED_MODEL")
    parser.add_argument("--pairs", action="store_true", help="only ask the model which of the known pairs are replacements")
    parser.add_argument("--size", type=int, default=2, help="with --pairs: pairs in one request")
    parser.add_argument("--tuning", action="store_true", help="with --pairs: leave out the pairs that are held back")
    parser.add_argument("--second", action="store_true", help="with --pairs: ask only what would be lost, about the pairs where that decides")
    parser.add_argument("--pause", type=float, default=0, help="with --pairs: seconds between requests")
    parser.add_argument("--labels", action="store_true", help="with --live: ask for the kind of each fact")
    parser.add_argument("--quotes", action="store_true", help="with --live: ask for the owner's words behind each rule of theirs")
    parser.add_argument("--file", type=Path, default=CASES, help="another file with cases")
    parser.add_argument("--save", type=Path, help="with --live: add what the model answered and what was stored to this file, one line for each case")
    parser.add_argument("--goals", help="only these, such as 1,guard")
    parser.add_argument("--case", help="only cases whose name contains this")
    parser.add_argument("--seconds", type=float, help="start no further case after this long")
    parser.add_argument("--filler", type=int, default=400, help="unrelated facts to add")
    parser.add_argument("--verbose", action="store_true", help="also show what each failed check saw")
    parser.add_argument("--passing", action="store_true", help="print only the names of passing checks, as tests/eval_memory_passing.txt lists them")
    args = parser.parse_args()
    cases, live = json.loads(args.file.read_text()), None
    if args.goals:
        cases = [case for case in cases if str(case["goal"]) in args.goals.split(",")]
    if args.case:
        cases = [case for case in cases if args.case in case["name"]]
    if args.pairs:
        logging.basicConfig(stream=sys.stdout, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
        logging.getLogger("archivum").setLevel(logging.INFO)  # one line for each request: seconds, tokens, cut off
        live = Timed(Extractor(os.environ["ARCHIVUM_LLM_BASE_URL"], os.environ["ARCHIVUM_LLM_API_KEY"], os.environ["ARCHIVUM_LLM_MODEL"],
                               parse_extra_body(os.environ.get("ARCHIVUM_LLM_EXTRA_BODY"))))
        if args.second:
            live.extract.confirm = lambda pairs: [None if lost is None else "" if lost else "Nothing lost." for lost in live.lost(pairs)]
        passed = judge_pairs(live, args.size, args.pause, args.tuning, args.second)
        sys.exit(0 if passed else 1)
    with tempfile.TemporaryDirectory() as folder:
        template = new_template(folder, args.filler)
        if args.live:
            url, key = os.environ["ARCHIVUM_LLM_BASE_URL"], os.environ["ARCHIVUM_LLM_API_KEY"]
            live = Timed(Extractor(url, key, os.environ["ARCHIVUM_LLM_MODEL"], parse_extra_body(os.environ.get("ARCHIVUM_LLM_EXTRA_BODY")),
                                   labels=args.labels, quotes=args.quotes))
            template.attach_embedder(Embedder(url, key, os.environ["ARCHIVUM_EMBED_MODEL"], timeout=5.0))
            embed_pending(template, template.embedder)  # once; every case copies it
        def save(result):
            with args.save.open("a") as file:
                file.write(json.dumps(result, ensure_ascii=False) + "\n")
        rows, failed, left_out = evaluate(template, folder, cases, live, args.seconds, save if args.save else None)
    if args.passing:
        print("\n".join(row["name"] for row in rows if row["counted"] and row["passed"]))
        return
    for row in rows:
        print(f"{'  - ' if not row['counted'] else 'pass' if row['passed'] else 'FAIL'}  {row['name']}")
        if args.verbose and row["counted"] and not row["passed"]:
            print(f"        saw: {row['seen']}")
    modes = "/".join(sorted({row["mode"] for row in rows})) or "no"
    print(f"\n{'live model' if live else 'scripted replies'}, {modes} recall, {args.filler} other facts")
    for goal, (passed, counted) in totals(rows).items():
        print(f"  {'goal ' if goal != 'guard' else ''}{goal}: {passed}/{counted}")
    if live and live.seconds:
        print(f"  {len(live.seconds)} model requests, {sum(live.seconds):.0f} s, slowest {max(live.seconds):.1f} s, {live.characters} characters of text and facts")
        print(f"  {len(live.checks)} replacement checks, {sum(live.checks):.0f} s")
    if left_out:
        print(f"  left out by the time limit: {', '.join(left_out)}")
    if failed:
        print(f"  NOT PROCESSED and not counted: {', '.join(f'{name} ({error})' for name, error in failed.items())}")
        sys.exit(1)


if __name__ == "__main__":
    main()
