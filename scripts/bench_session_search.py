"""Storage and speed cost of session search on a synthetic database.

    uv run python scripts/bench_session_search.py --sources 1200 --facts 4300

Builds the same made-up memory twice, without and with chunks, and measures both. Sources average
about 12 KB (ten messages) with one or two tool errors each; the words follow a natural-language-like
frequency curve. These shapes are assumptions, not measurements of a real database. All in a
temporary directory; no other database is opened.
"""
import argparse
import statistics
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1]))
from archivum_v2.api import brief_text  # noqa: E402
from archivum_v2.memory import DEFAULT_SCOPE, Memory  # noqa: E402
from archivum_v2.records import Records  # noqa: E402
from archivum_v2.transcripts import Transcripts  # noqa: E402

REPOS = [f"github.com/synthetic/repo-{n}" for n in range(20)]
WORDS = 30000


class Text:
    """Made-up text with a Zipf-like word distribution."""

    def __init__(self, seed=7):
        self.random = np.random.default_rng(seed)
        letters = np.array(list("abcdefghijklmnoprstuvwz"))
        self.words = np.array(["".join(self.random.choice(letters, size)) for size in self.random.integers(3, 11, WORDS)])
        weights = 1 / np.arange(1, WORDS + 1) ** 1.05
        self.edges = np.cumsum(weights / weights.sum())

    def of(self, chars):
        count = max(3, int(chars / 7.5))
        chosen = self.words[np.minimum(np.searchsorted(self.edges, self.random.random(count)), WORDS - 1)]
        return " ".join(chosen)


def build(path, sources, facts, with_chunks):
    text = Text()
    memory = Memory(path)
    transcripts = Transcripts(memory, {"private"})
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    source_ids = []
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        for number in range(sources):
            when = start + timedelta(minutes=30 * number)
            chunks = [{"role": "user" if turn % 2 == 0 else "assistant", "at": (when + timedelta(seconds=turn)).isoformat(),
                       "text": text.of(text.random.lognormal(6.6, 1.0))} for turn in range(10)]
            body = "\n\n".join(f"[{chunk['at']}] {chunk['role']}: {chunk['text']}" for chunk in chunks)
            for _ in range(int(text.random.integers(0, 4))):
                chunks.append({"role": "error", "at": (when + timedelta(seconds=20)).isoformat(), "text": text.of(text.random.lognormal(6.5, 1.0))})
            source_id = uuid.uuid4().hex
            source_ids.append(source_id)
            database.execute(
                "INSERT INTO sources(id, scope_id, agent, external_id, text, digest, recorded_at, status, processed, author_id, repo_id, branch, session_id) "
                "VALUES (?, ?, 'claude', ?, ?, 'x', ?, 'done', ?, 'owner', ?, 'main', ?)",
                (source_id, DEFAULT_SCOPE, source_id, body, when.isoformat(), len(body), REPOS[number // 4 % 20], f"session-{number // 4}"))
            if with_chunks:
                transcripts._store(database, source_id, chunks)
        for number in range(facts):
            fact_id, source_id = uuid.uuid4().hex, source_ids[number % sources]
            database.execute(
                "INSERT INTO facts(id, scope_id, text, occurred_at, recorded_at, source_id, topic) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fact_id, DEFAULT_SCOPE, text.of(110), start.isoformat(), (start + timedelta(minutes=number)).isoformat(), source_id,
                 f"project:repo-{number % 20}:p{number}"))
            database.execute("INSERT INTO fact_sources VALUES (?, ?, ?)", (DEFAULT_SCOPE, fact_id, source_id))
        memory._sync_index(database)
    return memory, transcripts, text


def timed(action, inputs):
    """Median and 95th percentile elapsed time, then median CPU time, which other load on the machine disturbs less."""
    elapsed, processor = [], []
    for value in inputs:
        begun, used = time.perf_counter(), time.process_time()
        action(value)
        elapsed.append((time.perf_counter() - begun) * 1000)
        processor.append((time.process_time() - used) * 1000)
    elapsed.sort()
    return f"{statistics.median(elapsed):8.1f} {elapsed[min(len(elapsed) - 1, int(len(elapsed) * 0.95))]:8.1f} {statistics.median(processor):8.1f}"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--sources", type=int, default=1200)
    parser.add_argument("--facts", type=int, default=4300)
    parser.add_argument("--rounds", type=int, default=40)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        begun = time.perf_counter()
        plain, _, _ = build(folder / "plain.sqlite", args.sources, args.facts, False)
        built = time.perf_counter()
        memory, transcripts, text = build(folder / "chunks.sqlite", args.sources, args.facts, True)
        print(f"{args.sources} sources, {args.facts} facts (built in {built - begun:.0f} s and {time.perf_counter() - built:.0f} s)")
        with memory.connect() as database:
            chunks, chars = database.execute("SELECT COUNT(*), SUM(length(text)) FROM source_chunks").fetchone()
            body = database.execute("SELECT SUM(length(text)) FROM sources").fetchone()[0]
        before, after = ((folder / name).stat().st_size / 1e6 for name in ("plain.sqlite", "chunks.sqlite"))
        print(f"source text {body / 1e6:.1f} MB; {chunks} chunks holding {chars / 1e6:.1f} MB")
        print(f"file without chunks {before:.1f} MB, with {after:.1f} MB: +{after - before:.1f} MB ({after / before:.2f}x)")

        records = Records(memory, transcripts)
        for number in range(100):
            records.add_problem(text.of(80), project=f"repo-{number % 20}")
        rounds = range(args.rounds)
        rare = [str(text.words[int(text.random.integers(3000, 20000))]) for _ in rounds]
        typical = [" ".join(text.words[text.random.integers(50, 5000, 4)]) for _ in rounds]
        common = [" ".join(text.words[text.random.integers(0, 40, 8)]) for _ in rounds]
        hits = [hit["id"] for query in typical for hit in transcripts.search(query, limit=1)]

        def capture(target, on):
            def run(number):
                chunk = {"role": "user", "text": text.of(1000), "at": datetime.now(timezone.utc).isoformat()}
                items = [chunk] * 10 + [{**chunk, "role": "error"}] * 2
                target.capture("claude", uuid.uuid4().hex, "\n\n".join(item["text"] for item in items[:10]), session_id="new",
                               on_insert=on.recorder(items, DEFAULT_SCOPE) if on else None)
            return run

        def brief(sessions):
            def run(number):
                name = f"repo-{number % 20}"
                extra = "\n\n".join([records.open_text(name), transcripts.recent_text(name)]) if sessions else ""
                brief_text(memory, name, name, recent=extra)
            return run

        print("milliseconds                       median      p95      CPU")
        for label, action, inputs in (
            ("search, one rare word", transcripts.search, rare),
            ("search, four ordinary words", transcripts.search, typical),
            ("search, eight very common words", transcripts.search, common),
            ("search, four words, one project", lambda query: transcripts.search(query, project="repo-3"), typical),
            ("search, current project first", lambda query: transcripts.search(query, current="repo-3"), typical),
            ("get_session", transcripts.get_session, hits),
            ("brief without new sections", brief(False), rounds),
            ("brief with new sections", brief(True), rounds),
            ("recall, database without chunks", plain.recall, typical),
            ("recall, database with chunks", memory.recall, typical),
            ("capture 10 KB without chunks", capture(plain, None), rounds),
            ("capture 10 KB with chunks", capture(memory, transcripts), rounds),
            ("record a problem", lambda n: records.add_problem(text.of(80), project="repo-1"), range(10)),
        ):
            print(f"{label:33s}{timed(action, inputs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
