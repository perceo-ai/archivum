import re
import sqlite3
from datetime import datetime, timedelta, timezone
from random import Random

import httpx
import pytest

from archivum_v2.api import GAVE_UP, MAX_FAILURES, MIN_PIECE_CHARS, PIECE_CHARS, next_piece, process_pending
from archivum_v2.memory import Memory


def transcript(size):
    line = "user: a line of conversation about the garden app\n"
    return (line * (size // len(line) + 1))[:size]


def make_due(memory):
    with memory.connect() as database:
        database.execute("UPDATE sources SET retry_at = NULL")


def wait_seconds(memory):
    retry_at = memory.pending()[0]["retry_at"]
    return (datetime.fromisoformat(retry_at) - datetime.now(timezone.utc)).total_seconds() if retry_at else 0


def test_pieces_cover_the_text_exactly_and_prefer_line_breaks():
    for text in (transcript(372008), "x" * 120001, "short", "\n" + "y" * 60000):
        pieces, start = [], 0
        while start < len(text):
            end = next_piece(text, start)
            assert start < end <= start + PIECE_CHARS
            pieces.append(text[start:end])
            start = end
        assert "".join(pieces) == text
    assert transcript(372008)[: next_piece(transcript(372008), 0)].endswith("\n")


def conversation(seed, statements=400):
    """Messages of very different lengths, each made of numbered statements, some with line breaks inside."""
    random, messages, number = Random(seed), [], 0
    while number < statements:
        said = []
        for _ in range(random.choice([1, 1, 3, 12, 40])):
            said.append(f"Shelf {number} holds {'very ' * random.randrange(12)}old maps.")
            number += 1
        messages.append(f"[2026-03-{1 + len(messages) % 28:02}T09:00:00.000Z] {random.choice(['user', 'assistant'])}: " + random.choice([" ", "\n"]).join(said))
    return "\n".join(messages), number


def cut(text):
    pieces, start = [], 0
    while start < len(text):
        end = next_piece(text, start)
        pieces.append(text[start:end])
        start = end
    return pieces


def test_a_long_text_starts_in_pieces_that_a_busy_model_still_answers():
    assert PIECE_CHARS == 10000 and max(map(len, cut(transcript(50000)))) <= 10000


@pytest.mark.parametrize("seed", range(20))
def test_no_statement_is_cut_or_repeated_where_two_pieces_meet(seed):
    text, count = conversation(seed)
    pieces = cut(text)
    assert "".join(pieces) == text and len(pieces) > 2
    found = [int(number) for piece in pieces for number in re.findall(r"Shelf (\d+) holds (?:very )*old maps\.", piece)]
    assert found == list(range(count))


def test_a_piece_begins_with_a_message_and_its_time_when_one_is_near(tmp_path):
    message = "[2026-03-04T09:00:00.000Z] user: " + "First line.\nSecond line.\n" * 40
    assert all(piece.startswith("[2026-03-04T") for piece in cut(message * 40))


@pytest.mark.parametrize("line", ["The old map hangs in the hall. " * 900, "maps and shelves and lamps " * 1000])
def test_a_long_line_is_cut_between_sentences_or_at_least_between_words(line):
    for piece in cut(line)[:-1]:
        assert piece.endswith(". " if "." in line else " ")


def test_a_long_line_stays_with_the_short_one_that_says_who_speaks():
    start = "[2026-03-04T09:00:00.000Z] user: Here is the log:\n"
    first = cut(start + "The old map hangs in the hall. " * 2000)[0]
    assert first.startswith(start) and len(first) > PIECE_CHARS // 2 and first.endswith(". ")


def test_large_source_is_extracted_in_pieces_and_kept_whole(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text = transcript(200946)
    source = memory.capture("claude", "session/1", text)
    seen = []

    def extractor(piece, candidates):
        seen.append((piece, [fact["text"] for fact in candidates]))
        return [{"text": f"Fact {len(seen)}"}]

    process_pending(memory, extractor)
    assert "".join(piece for piece, _ in seen) == text
    assert len(seen) == 21
    assert "Fact 1" in seen[1][1]  # earlier pieces' facts are offered to later ones
    assert memory.source_status(source) == "done"
    assert memory.sources()[0]["text"] == text
    assert {fact["source_id"] for fact in memory.recall()} == {source}


def numbered(count):
    """A long text with a statement of its own in every part, and one that keeps coming back."""
    return "".join(f"user: Room {number} is painted.\n" + "user: talk about the garden app\n" * 60 + "user: The owner likes tea.\n" for number in range(count))


def slow_model(piece, candidates):
    """Finds every statement, but only answers in time when it is given little enough."""
    if len(piece) > 25000:
        raise httpx.ReadTimeout("slow")
    return [{"text": text, "topic": "home"} for text in dict.fromkeys(re.findall(r"Room \d+ is painted\.|The owner likes tea\.", piece))]


def expected(count):
    return sorted([f"Room {number} is painted." for number in range(count)] + ["The owner likes tea."])


def test_a_long_text_yields_the_facts_of_all_its_parts_once(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text = numbered(100)
    assert len(text) > 190000
    source = memory.capture("claude", "session/1", text)
    process_pending(memory, slow_model)
    assert memory.source_status(source) == "done"
    assert sorted(fact["text"] for fact in memory.history()) == expected(100)


def test_a_text_begun_in_larger_pieces_goes_on_without_repeating_facts(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text = numbered(50)
    source = memory.capture("claude", "session/1", text)
    done = next_piece(text, 0, 50000)  # what a server with larger pieces had finished before it failed twice
    memory.apply(source, [{"text": fact, "topic": "home"} for fact in dict.fromkeys(re.findall(r"Room \d+ is painted\.|The owner likes tea\.", text[:done]))], processed=done)
    memory.failure(source, "extraction failed: ReadTimeout")
    seen = []
    process_pending(memory, lambda piece, candidates: seen.append(piece) or slow_model(piece, candidates))
    assert "".join(seen) == text[done:]
    assert sorted(fact["text"] for fact in memory.history()) == expected(50)


class SlowModel:
    """Answers in time only when given at most `answers_up_to` characters, and says which pieces it read."""

    def __init__(self, answers_up_to):
        self.answers_up_to, self.asked, self.read = answers_up_to, [], []

    def __call__(self, piece, candidates):
        self.asked.append(len(piece))
        if len(piece) > self.answers_up_to:
            raise httpx.ReadTimeout("slow")
        self.read.append(piece)
        return slow_model(piece, candidates)


def run_until_settled(memory, model, runs=60):
    """Let every retry come due at once. Returns how many runs still asked the model."""
    for run in range(runs):
        before = len(model.asked)
        make_due(memory)
        process_pending(memory, model)
        if len(model.asked) == before:
            return run
    raise AssertionError("still retrying")


@pytest.mark.parametrize("answers_up_to", [6000, 2500])
def test_a_text_that_keeps_timing_out_gets_through_in_smaller_pieces(tmp_path, answers_up_to):
    memory = Memory(tmp_path / "brain.sqlite")
    text, model = numbered(30), SlowModel(answers_up_to)
    source = memory.capture("claude", "session/1", text)
    run_until_settled(memory, model)
    assert memory.source_status(source) == "done"
    assert "".join(model.read) == text  # every part read once, in order
    assert sorted(fact["text"] for fact in memory.history()) == expected(30)


def test_a_timeout_after_saved_pieces_repeats_none_of_them(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text, model = numbered(30), SlowModel(PIECE_CHARS)
    source = memory.capture("claude", "session/1", text)

    def slower_later(piece, candidates):
        model.answers_up_to = 6000 if len(model.read) >= 2 else PIECE_CHARS
        return model(piece, candidates)

    process_pending(memory, slower_later)
    assert len(model.read) == 2 and memory.source(source)["processed"] == len("".join(model.read))
    for _ in range(5):
        make_due(memory)
        process_pending(memory, slower_later)
    assert memory.source_status(source) == "done"
    assert "".join(model.read) == text
    assert sorted(fact["text"] for fact in memory.history()) == expected(30)


def test_only_the_text_that_timed_out_gets_smaller_pieces(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.capture("claude", "session/1", "stuck " + transcript(8000))
    memory.capture("claude", "session/2", "other " + transcript(9000))
    asked = []

    def model(piece, candidates):
        asked.append((piece[:5], len(piece)))
        if piece.startswith("stuck") and len(piece) > 5000:
            raise httpx.ReadTimeout("slow")
        return []

    process_pending(memory, model)
    process_pending(memory, model)
    assert asked[:2] == [("stuck", 8006), ("other", 9006)]
    assert len(asked) == 4 and all(size <= 5000 for _, size in asked[2:])
    assert memory.pending() == []


def test_a_text_that_always_times_out_is_left_after_a_limit(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text, asked = numbered(10), []

    def model(piece, candidates):
        asked.append(piece)
        if piece != "fine":
            raise httpx.ReadTimeout("slow")
        return []

    stuck = memory.capture("claude", "session/stuck", text)
    for run in range(MAX_FAILURES + 5):
        other = memory.capture("claude", f"session/{run}", "fine")
        make_due(memory)
        process_pending(memory, model)
        assert memory.source_status(other) == "done"
    tried = [piece for piece in asked if piece != "fine"]
    assert len(tried) == MAX_FAILURES and len(tried[-1]) <= MIN_PIECE_CHARS
    kept = memory.source(stuck)
    assert (kept["status"], kept["text"], kept["error"]) == ("failed", text, GAVE_UP)


def test_an_outage_longer_than_the_limit_gives_up_no_text(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    model = SlowModel(0)
    waiting = [memory.capture("claude", "session/long", numbered(10))]
    waiting += [memory.capture("claude", f"session/{number}", f"user: Room {number} is painted.\n") for number in range(100, 103)]
    for _ in range(MAX_FAILURES + 10):
        make_due(memory)
        process_pending(memory, model)
    assert {memory.source_status(source) for source in waiting} == {"failed"}
    assert GAVE_UP not in {source["error"] for source in memory.sources()}

    calls = len(model.asked)  # the model comes back in the middle of a round, after two more timeouts

    def back_again(piece, candidates):
        model.answers_up_to = PIECE_CHARS if len(model.asked) >= calls + 2 else 0
        return model(piece, candidates)

    make_due(memory)
    process_pending(memory, back_again)
    assert GAVE_UP not in {source["error"] for source in memory.sources()}
    make_due(memory)
    process_pending(memory, back_again)
    assert {memory.source_status(source) for source in waiting} == {"done"}
    rooms = [f"Room {number} is painted." for number in range(100, 103)]
    assert sorted(fact["text"] for fact in memory.history()) == sorted(expected(10) + rooms)


def test_a_stuck_text_alone_is_not_given_up_but_waits_an_hour_between_tries(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    stuck, model = memory.capture("claude", "session/1", numbered(10)), SlowModel(0)
    for _ in range(MAX_FAILURES + 5):
        make_due(memory)
        process_pending(memory, model)
        asked = len(model.asked)
        if memory.source(stuck)["attempts"] > 1:
            process_pending(memory, model)  # the next cycle comes too early for it
            assert len(model.asked) == asked
    assert memory.source(stuck)["error"] != GAVE_UP
    assert round(wait_seconds(memory) / 60) == 60
    model.answers_up_to = MIN_PIECE_CHARS
    make_due(memory)
    process_pending(memory, model)
    assert memory.source_status(stuck) == "done"


def test_a_text_at_the_limit_is_tried_after_the_others(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    stuck = memory.capture("claude", "session/1", "stuck")
    for _ in range(MAX_FAILURES - 1):
        memory.failure(stuck, f"extraction failed: ReadTimeout in pieces of {MIN_PIECE_CHARS}")
    memory.capture("claude", "session/2", "first")
    memory.capture("claude", "session/3", "second")
    make_due(memory)
    seen = []
    process_pending(memory, lambda piece, candidates: seen.append(piece) or [])
    assert seen == ["first", "second", "stuck"]


def test_a_text_that_failed_often_before_is_still_tried_in_smaller_pieces(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text, model = numbered(10), SlowModel(MIN_PIECE_CHARS)
    source = memory.capture("claude", "session/1", text)
    for _ in range(MAX_FAILURES + 5):  # by a server that only knew full pieces
        memory.failure(source, "extraction failed: ReadTimeout")
    run_until_settled(memory, model)
    assert memory.source_status(source) == "done"
    assert max(model.asked) <= PIECE_CHARS // 2
    assert sorted(fact["text"] for fact in memory.history()) == expected(10)


def test_progress_starts_the_limit_over(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture("claude", "session/1", numbered(10))
    for _ in range(MAX_FAILURES - 1):
        memory.failure(source, f"extraction failed: ReadTimeout in pieces of {MIN_PIECE_CHARS}")
    model = SlowModel(PIECE_CHARS)

    def once(piece, candidates):
        model.answers_up_to = 0 if model.read else PIECE_CHARS
        return model(piece, candidates)

    make_due(memory)
    process_pending(memory, once)
    row = memory.source(source)
    assert row["processed"] and row["attempts"] == 1 and row["error"] != GAVE_UP


def test_nul_characters_do_not_end_a_source_early(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text = "a\x00" + transcript(120000)
    memory.capture("claude", "session/1", text)
    seen = []
    process_pending(memory, lambda piece, candidates: seen.append(piece) or [])
    assert "".join(seen) == text
    assert memory.pending() == []


def test_failure_resumes_at_the_failed_piece(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    text = transcript(120000)
    memory.capture("claude", "session/1", text)
    calls = []

    def flaky(piece, candidates):
        calls.append(piece)
        if len(calls) == 2:
            raise httpx.ReadError("broken")
        return [{"text": f"Fact {len(calls)}"}]

    process_pending(memory, flaky)
    assert memory.pending()[0]["error"] == "extraction failed: ReadError"
    assert [fact["text"] for fact in memory.recall()] == ["Fact 1"]
    process_pending(memory, flaky)
    assert memory.pending() == []
    assert calls[1] == calls[2]
    assert calls[0] + "".join(calls[2:]) == text


def test_repeated_failures_back_off_but_an_unreachable_provider_does_not(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.capture("claude", "session/1", "text")

    def failing(error):
        def extractor(piece, candidates):
            raise error
        return extractor

    for _ in range(5):
        process_pending(memory, failing(httpx.ConnectError("down")))
        assert wait_seconds(memory) == 0
    waits = []
    for _ in range(10):
        process_pending(memory, failing(httpx.ReadTimeout("slow")))
        waits.append(round(wait_seconds(memory) / 60))
        make_due(memory)
    assert waits == [0, 1, 2, 4, 8, 16, 32, 60, 60, 60]


def test_waiting_source_is_skipped_without_blocking_others(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    stuck = memory.capture("claude", "session/1", "stuck")
    memory.failure(stuck, "slow")
    memory.failure(stuck, "slow")
    other = memory.capture("claude", "session/2", "fine")
    seen = []
    process_pending(memory, lambda piece, candidates: seen.append(piece) or [])
    assert seen == ["fine"]
    assert memory.source_status(other) == "done"
    assert memory.source_status(stuck) == "failed"


def test_existing_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "brain.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("""CREATE TABLE sources (
            id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL, text TEXT NOT NULL, digest TEXT NOT NULL,
            recorded_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', error TEXT, UNIQUE(agent, external_id))""")
        database.execute("INSERT INTO sources VALUES ('s1', 'claude', 'e1', 'old text', 'd', '2026-12-20', 'failed', 'extraction failed: ReadTimeout')")
    memory = Memory(path)
    Memory(path)  # opening again is harmless
    process_pending(memory, lambda piece, candidates: [{"text": "The owner likes tea"}])
    fact = memory.recall("tea")[0]
    assert fact["source_id"] == "s1"
    memory.correct(fact["id"], "The owner likes coffee")
    assert memory.recall("coffee")
