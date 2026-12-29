"""How many replacements the model proposes and which check stops them: numbers in the log, never what a text says."""
import json
import logging

import httpx
import pytest

from archivum_v2.api import process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.memory import Memory
from archivum_v2.replacing import LOST_PROMPT

OWNER, WILLOW = "user: for tidepool", "user: From Willow (agent manager). For Tidepool."
OLD = "Tidepool runs on basalt."
YES = {"old": "basalt", "new": "juniper", "why": "It moved.", "lost": [], "replaces": True}
ENDED = [{"quote": "Tidepool runs on basalt", "status": "ended"}]


@pytest.fixture
def lines(tmp_path, monkeypatch, caplog):
    """Read one text whose facts the model gives as `items`; it then answers the two checks. The new log lines about proposals."""
    caplog.set_level(logging.INFO, logger="archivum")
    memory = Memory(tmp_path / "brain.sqlite")

    def read(day, items, first=YES, second=ENDED, who=OWNER):
        def post(url, **request):
            asked, message = (part["content"] for part in request["json"]["messages"])
            if '"existing_facts"' in message:
                known = {fact["text"]: fact["id"] for fact in json.JSONDecoder().raw_decode(message)[0]["existing_facts"]}
                answer = {"facts": [{"d": f"2026-08-{day:02}", **item, "s": known.get(item.get("s"), item.get("s"))} for item in items]}
            else:
                parts = asked == LOST_PROMPT
                if (second if parts else first) is None:
                    raise httpx.ReadTimeout("slow")
                answer = {"answers": [{"n": n, **({"parts": second} if parts else first)} for n in range(1, 9)]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]}, request=httpx.Request("POST", url))
        monkeypatch.setattr(httpx, "post", post)
        caplog.clear()
        memory.capture("claude", str(day), f"[2026-08-{day:02}T10:00:00.000Z] {who}\n[2026-08-{day:02}T10:01:00.000Z] assistant: Done: Tidepool, basalt, juniper.")
        process_pending(memory, Extractor("http://model.test", "key", "model"))
        return [line for line in caplog.messages if line.startswith("replacements proposed")]
    return read


def fact(text, replaces=None):
    return {"f": text, "t": "project:tidepool:host", **({"s": replaces} if replaces else {})}


MOVED = [fact("Tidepool runs on juniper.", OLD)]


def test_what_passes_every_check_is_accepted(lines):
    assert lines(2, [fact(OLD)]) == ["replacements proposed (owner): facts 1, proposed 0, accepted 0"]
    assert lines(3, MOVED) == ["replacements proposed (owner): facts 1, proposed 1, accepted 1"]


@pytest.mark.parametrize("day, answers, stopped", [
    (3, {"first": {"replaces": False}}, "first question"),
    (3, {"second": [{"quote": "Tidepool runs", "status": "still true"}]}, "second question"),
    (3, {"first": None}, "no answer"),
    (1, {}, "older"),
    (3, {"day": "none"}, "past or undated"),
])
def test_the_check_that_stops_a_proposal_is_counted(lines, day, answers, stopped):
    lines(2, [fact(OLD)])
    undated = {"d": answers.pop("day")} if "day" in answers else {}
    assert lines(day, [{**MOVED[0], **undated}], **answers) == [f"replacements proposed (owner): facts 1, proposed 1, accepted 0, {stopped} 1"]


def test_the_owners_texts_and_others_are_counted_apart(lines):
    lines(2, [fact("The owner wants Tidepool on basalt.")])
    proposal = [fact("The owner wants Tidepool on juniper.", "The owner wants Tidepool on basalt.")]
    assert lines(3, proposal, who=WILLOW) == ["replacements proposed (others): facts 1, proposed 1, accepted 0, speaker 1"]
    assert lines(4, proposal) == ["replacements proposed (owner): facts 1, proposed 1, accepted 1"]


def test_an_answer_that_names_no_fitting_fact(lines):
    lines(2, [fact(OLD)])
    assert lines(3, [fact("Orchard grows pears.", "k77")]) == ["replacements proposed (owner): facts 1, proposed 1, accepted 0, no such fact 1"]


def test_only_numbers_and_fixed_words_are_logged(lines):
    lines(2, [fact(OLD)])
    [line] = lines(3, MOVED + [fact("Meadow is granite.", "Meadow")], first={"replaces": False})
    assert line == "replacements proposed (owner): facts 2, proposed 2, accepted 0, first question 1, no such fact 1"
