"""A piece that lies inside one long message holds no time. It belongs to that message, so its facts are from that day."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from archivum_v2.api import PIECE_CHARS, process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.memory import Memory
from archivum_v2.replacing import with_its_time

SAID = "[2026-03-04T09:00:00.000Z] user: Tell me about the harbour.\n\n[2026-03-05T10:00:00.000Z] assistant: "
LONG = SAID + "The harbour log goes on. " * 1000


@pytest.fixture
def pieces(monkeypatch):
    """What the model was sent. It dates every fact today, as it does when it sees no time."""
    sent = []

    def post(url, **kwargs):
        sent.append(json.JSONDecoder().raw_decode(kwargs["json"]["messages"][1]["content"])[0]["source"])
        fact = {"f": f"The harbour has quay {len(sent)}.", "t": f"project:harbour:quay-{len(sent)}", "d": datetime.now(timezone.utc).date().isoformat()}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"facts": [fact]})}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    return sent


def read(memory, text):
    source = memory.capture("codex", "harbour", text)
    process_pending(memory, Extractor("https://provider.example/v1", "test", "model"))
    assert memory.source_status(source) == "done"
    with memory.connect() as database:
        return [row["occurred_at"] for row in database.execute("SELECT occurred_at FROM facts")]


def test_a_fact_from_the_middle_of_a_long_message_gets_the_day_of_that_message(tmp_path, pieces):
    days = read(Memory(tmp_path / "brain.sqlite"), LONG)
    assert len(pieces) == len(days) > 2 and set(days) == {"2026-03-05"}


def test_the_model_sees_the_time_and_sender_of_the_message_and_every_word_once(tmp_path, pieces):
    read(Memory(tmp_path / "brain.sqlite"), LONG)
    head = "[2026-03-05T10:00:00.000Z] assistant: "
    assert all(piece.startswith(head) and len(piece) <= PIECE_CHARS + len(head) for piece in pieces[1:])
    assert pieces[0] + "".join(piece.removeprefix(head) for piece in pieces[1:]) == LONG


def test_a_text_without_any_time_is_read_as_it_is(tmp_path, pieces):
    text = "The harbour log goes on. " * 1000
    read(Memory(tmp_path / "brain.sqlite"), text)
    assert "".join(pieces) == text


@pytest.mark.parametrize("start", ["[2026-03-04", "about", "[2026-03-05"])
def test_a_piece_with_a_time_of_its_own_stays_as_it_is(start):
    at = SAID.index(start)
    assert with_its_time(SAID, at, SAID[at:]) == SAID[at:]


def test_an_impossible_time_is_passed_over():
    text = "[2026-03-04T09:00:00Z] user: one\n[2026-99-99T00:00:00Z] user: two three"
    assert with_its_time(text, text.index("three"), "three") == "[2026-03-04T09:00:00Z] user: three"
