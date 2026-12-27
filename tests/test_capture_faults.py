"""Ordinary capture survives broken characters and long runs of blank lines, and changes nothing else."""
import json
import random
import re
import time

import pytest

from archivum_v2.hooks import Spool, extract_line
from archivum_v2.redaction import PATTERNS, redact


def line(text, role="user"):
    return json.dumps({"type": role, "timestamp": "2026-12-27T00:00:00Z", "message": {"role": role, "content": text}}).encode() + b"\n"


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("bad", [
    line("bad \ud83d cut"),  # half of an emoji
    line("bad X cut").replace(b"X", b"\xff"),  # a byte that is not UTF-8
])
def test_a_broken_character_never_stops_capture(tmp_path, bad, search):
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(bad)
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "s", transcript, "http://here", search=search)
    with transcript.open("ab") as stream:
        stream.write(line("second"))
    spool.capture("claude", "s", transcript, "http://here", search=search)
    stored = [item["text"] for item in spool.pending("http://here")]
    assert stored == ["[2026-12-27T00:00:00Z] user: bad \ufffd cut", "[2026-12-27T00:00:00Z] user: second"]
    json.dumps(stored, ensure_ascii=False).encode()  # as the upload does


def test_a_transcript_without_any_readable_record_is_reported_and_read_again(tmp_path):
    """It may be a new format. Once a record can be read, the ones before it are passed: see test_large_records."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b'{"broken\n')
    with pytest.raises(ValueError, match="no supported conversation records; cursor not advanced"):
        Spool(tmp_path / "spool.sqlite").capture("claude", "s", transcript, "http://here")


def test_ordinary_characters_are_unchanged():
    text = "caf\u00e9 \U0001f600 \u4f60\u597d \x00 \u2028 end"
    assert extract_line(line(text)) == f"[2026-12-27T00:00:00Z] user: {text}"


@pytest.mark.parametrize("unit", ["\n", "\n ", " \n", "\r\n", "a\n", "A=\n", "user: \n", "export\n", "token\n"])
def test_redaction_is_fast_on_long_runs(unit):
    begun = time.perf_counter()
    redact(unit * 20000)
    assert time.perf_counter() - begun < 1


def test_assignments_are_redacted_exactly_as_before():
    before = re.compile(r"(?m)^((?:\[[^\]\n]+\] )?(?:(?:user|assistant): )?\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*)[^\n]*")
    patterns = [(before, replacement) if "export" in pattern.pattern else (pattern, replacement) for pattern, replacement in PATTERNS]
    assert sum(pattern is before for pattern, _ in patterns) == 1
    parts = ["\n", "\n\n", " ", "\t", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u00a0", "=", "==", "KEY", "a_1", "9x", "export", "export ", "user: ", "assistant: ",
             "[t] ", "[", "] ", "value", "token", ": ", "\"", "x = y", "-"]
    choose = random.Random(11)
    for _ in range(60000):
        text = "".join(choose.choices(parts, k=choose.randint(1, 12)))
        expected = text
        for pattern, replacement in patterns:
            expected = pattern.sub(replacement, expected)
        assert redact(text) == expected, repr(text)
