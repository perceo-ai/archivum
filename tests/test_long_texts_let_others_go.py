"""Between two pieces of a long text other waiting texts are read, and the long text is still read to its end."""
from datetime import timedelta

import httpx
import pytest
from test_automatic import WATCH, automatic

from archivum_v2.api import MAX_FAILURES, process_pending
from archivum_v2.memory import Memory
from archivum_v2.reading_order import TEXTS_BETWEEN_PIECES as BETWEEN

PIECE = 100


@pytest.fixture
def memory(tmp_path, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.PIECE_CHARS", PIECE)
    monkeypatch.setattr("archivum_v2.api.MIN_PIECE_CHARS", PIECE // 4)
    return Memory(tmp_path / "brain.sqlite")


class Reader:
    """Notes the name of each text whenever a piece of it is read, and runs `during` meanwhile."""

    def __init__(self, during=lambda name: None):
        self.during, self.names, self.pieces = during, [], []

    def __call__(self, piece, candidates):
        self.names.append(piece[0])
        self.pieces.append(piece)
        self.during(piece[0])
        return []


def long(memory, name, pieces):
    return memory.capture("claude", name, name * PIECE * pieces)


def short(memory, *names):
    return [memory.capture("claude", name, name) for name in names]


def test_other_texts_go_between_the_pieces_of_a_long_one(memory):
    source = long(memory, "L", 4)
    short(memory, *"abcdefghijkl")
    reader = Reader()
    process_pending(memory, reader)
    order = "".join(reader.names)
    assert order.replace("L", "") == "abcdefghijkl"  # by arrival
    assert order.startswith("Labcd") and "LL" not in order.rstrip("L")
    assert max(map(len, order.split("L"))) <= BETWEEN  # the long text is not put off for longer
    assert memory.source_status(source) == "done" and order.count("L") == 4 and memory.pending() == []


def test_a_long_text_alone_is_read_straight_through(memory):
    long(memory, "L", 5)
    reader = Reader()
    process_pending(memory, reader)
    assert reader.names == ["L"] * 5 and memory.pending() == []


def test_a_text_that_arrives_meanwhile_does_not_wait_for_the_rest_of_a_long_one(memory):
    long(memory, "L", 4)
    reader = Reader(lambda name: len(reader.names) == 2 and short(memory, "a"))
    process_pending(memory, reader)
    assert reader.names == ["L", "L", "a", "L", "L"]


def test_a_long_text_is_read_to_its_end_although_others_keep_coming(memory):
    source = long(memory, "L", 4)
    names = iter("abcdefghijklmnopqrstuvwxyz" * 9)

    def another(name):
        if memory.source_status(source) != "done":
            short(memory, f"{next(names)}{len(reader.names)}")

    reader = Reader(another)
    process_pending(memory, reader)
    assert memory.source_status(source) == "done"
    assert max(map(len, "".join(reader.names).split("L"))) <= BETWEEN


def test_several_long_texts_all_finish_and_do_not_shut_out_short_ones(memory):
    sources = [long(memory, name, 4) for name in "LMNOPQR"]
    short(memory, *"abcdef")
    reader = Reader()
    process_pending(memory, reader)
    order = "".join(reader.names)
    assert {memory.source_status(source) for source in sources} == {"done"} and memory.pending() == []
    assert order.index("f") < 7 + 6 + 6  # each long text takes one turn first, then short ones share the turns with the rest
    assert all(order.count(name) == 4 for name in "LMNOPQR")


def test_other_texts_also_go_first_after_smaller_pieces_and_the_size_is_kept(memory):
    source = long(memory, "L", 1)
    for _ in range(2):
        memory.failure(source, f"extraction failed: ReadTimeout in pieces of {PIECE // 2}")
    with memory.connect() as database:
        database.execute("UPDATE sources SET retry_at = NULL")
    short(memory, *"abcdefgh")
    reader = Reader()
    process_pending(memory, reader)
    assert [len(piece) for piece in reader.pieces if piece[0] == "L"] == [PIECE // 4] * 4
    assert "LL" not in "".join(reader.names)[:10]


def test_a_failure_repeats_only_the_piece_that_failed(memory):
    source = long(memory, "L", 3)
    short(memory, *"abcdefgh")
    reader = Reader()

    def model(piece, candidates):
        if piece[0] == "L" and reader.names.count("L") == 1 and not model.failed:
            model.failed = True
            raise httpx.ReadTimeout("slow")
        return reader(piece, candidates)

    model.failed = False
    process_pending(memory, model)
    assert memory.source_status(source) == "failed" and memory.source(source)["processed"] == PIECE
    process_pending(memory, model)
    assert memory.source_status(source) == "done"
    assert "".join(piece for piece in reader.pieces if piece[0] == "L") == "L" * PIECE * 3


def test_a_long_text_deleted_meanwhile_is_not_read_on(memory):
    source = long(memory, "L", 3)
    short(memory, *"ab")
    reader = Reader(lambda name: name == "a" and memory.delete_source(source))
    process_pending(memory, reader)
    assert reader.names == ["L", "a", "b"]


def test_automatic_turns_still_wait_for_all_of_a_long_chat(memory):
    long(memory, "L", 3)
    memory.capture("claude", "watch", automatic(WATCH))
    short(memory, "a")
    reader = Reader()
    process_pending(memory, reader)
    assert reader.names[:4] == ["L", "a", "L", "L"] and memory.pending() == []


def test_a_chat_that_arrives_meanwhile_goes_before_waiting_automatic_turns(memory):
    long(memory, "L", 3)
    memory.capture("claude", "watch", automatic(WATCH))
    reader = Reader(lambda name: len(reader.names) == 1 and short(memory, "a"))
    process_pending(memory, reader)
    assert reader.names[:4] == ["L", "a", "L", "L"] and memory.pending() == []


def make_due(memory):
    with memory.connect() as database:
        database.execute("UPDATE sources SET retry_at = NULL")


def test_a_round_ends_after_a_while_so_that_failed_texts_get_their_turn(memory, monkeypatch):
    source = long(memory, "L", 6)
    short(memory, "f")

    def model(piece, candidates):
        if piece == "f" and "f" not in reader.names:
            reader.names.append("f")
            raise ValueError("unreadable answer")
        return reader(piece, candidates)

    def during(name):
        short(memory, f"{len(reader.names)}")  # another text arrives with every request, so the round never runs out
        if len(reader.names) == 8:  # as if an hour had passed
            monkeypatch.setattr("archivum_v2.api.ROUND_TIME", timedelta())

    reader = Reader(during)
    process_pending(memory, model)
    assert len(reader.names) == 8 and memory.source_status(source) == "pending" and reader.names.count("f") == 1
    monkeypatch.setattr("archivum_v2.api.ROUND_TIME", timedelta(hours=1))
    reader.during = lambda name: None
    process_pending(memory, model)
    assert reader.names.count("f") == 2 and memory.pending() == []


def test_a_long_text_that_needs_smaller_pieces_keeps_them_in_the_next_round(memory, monkeypatch):
    source = long(memory, "L", 2)
    memory.failure(source, f"extraction failed: ReadTimeout in pieces of {PIECE // 2}")
    reader = Reader(lambda name: len(reader.names) == 2 and monkeypatch.setattr("archivum_v2.api.ROUND_TIME", timedelta()))
    process_pending(memory, reader)
    assert [len(piece) for piece in reader.pieces] == [PIECE // 4] * 2
    monkeypatch.setattr("archivum_v2.api.ROUND_TIME", timedelta(hours=1))
    process_pending(memory, reader)
    assert [len(piece) for piece in reader.pieces] == [PIECE // 4] * 8 and memory.pending() == []


def test_a_text_at_the_retry_limit_still_comes_after_all_of_a_long_one(memory):
    long(memory, "L", 3)
    stuck = short(memory, "a", "c")[0]
    for _ in range(MAX_FAILURES - 1):
        memory.failure(stuck, "extraction failed: ReadTimeout")
    make_due(memory)
    reader = Reader()
    process_pending(memory, reader)
    assert reader.names == ["L", "c", "L", "L", "a"]
