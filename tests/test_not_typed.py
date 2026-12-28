"""User messages that Claude Code writes itself. Shapes from its transcripts of December 2026; all text is made up."""
import json

import pytest

from archivum_v2.hooks import NOT_TYPED, SUMMARY, Spool
from archivum_v2.speakers import OWNER, credited, speakers


def record(text, second=0, role="user", **fields):
    return {"type": role, "timestamp": f"2026-08-01T10:00:{second:02}.000Z", "message": {"role": role, "content": text}, **fields}


def captured(tmp_path, *records):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("".join(json.dumps(one) + "\n" for one in records))
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    [row] = spool.pending()
    return row["text"]


TIMER = {"isMeta": True, "promptSource": "system", "wakeupSource": "cron"}


@pytest.mark.parametrize("fields", [
    TIMER, {"isMeta": True, "promptSource": "system", "origin": {"kind": "auto-continuation"}}, {"isMeta": True},
    {"wakeupSource": "cron"},
])
def test_a_message_nobody_typed_is_marked_and_not_the_owners(tmp_path, fields):
    text = captured(tmp_path, record("Count the texts. Never skip one.", **fields), record("Counted.", 1, "assistant"))
    assert text == f"[2026-08-01T10:00:00.000Z] user: {NOT_TYPED}\n\nCount the texts. Never skip one.\n\n[2026-08-01T10:00:01.000Z] assistant: Counted."
    assert speakers(text) == ["an automatic message"]


@pytest.mark.parametrize("fields", [
    {}, {"isMeta": False}, {**TIMER, "promptSource": "typed"}, {**TIMER, "promptSource": "queued"}, {**TIMER, "origin": {"kind": "something-new"}}, {**TIMER, "origin": "new"}, {"promptSource": "sdk", "isMeta": False}, {"promptSource": "typed", "origin": {"kind": "human"}},
    {"isMeta": True, "origin": {"kind": "human"}}, {"isMeta": True, "origin": {"kind": "peer"}}, {"promptSource": "system", "origin": {"kind": "task-notification"}},
])
def test_other_messages_stay_as_they_are(tmp_path, fields):
    text = captured(tmp_path, record("Count the texts.", **fields), record("Counted.", 1, "assistant"))
    assert text.startswith("[2026-08-01T10:00:00.000Z] user: Count the texts.")


def test_the_owners_words_next_to_a_marked_message_stay_the_owners(tmp_path):
    text = captured(tmp_path, record([{"type": "text", "text": "A summary of the session so far."}], isCompactSummary=True), record("batch your pushes", 1), record("Yes.", 2, "assistant"))
    assert speakers(text) == ["a summary of the session", OWNER]


def test_a_summary_repeats_the_owner_and_wants_nothing_itself(tmp_path):
    text = captured(tmp_path, record("The user asked never to push on Fridays.", isCompactSummary=True), record("Going on.", 1, "assistant"))
    assert text.startswith(f"[2026-08-01T10:00:00.000Z] user: {SUMMARY}\n\nThe user asked")
    rule = {"text": "The owner never wants pushes on Fridays.", "topic": "owner:push-days"}
    assert credited([rule], text) == [{"text": "According to a summary of the session, the owner never wants pushes on Fridays.", "topic": None}]
    assert credited([rule], text, known=lambda stated: True) == [rule]


def test_the_agents_own_messages_are_never_marked(tmp_path):
    text = captured(tmp_path, record("hello", isMeta=False), record("Counted.", 1, "assistant", isMeta=True))
    assert NOT_TYPED not in text


def test_a_secret_in_a_marked_message_is_still_removed(tmp_path):
    assert "sk-ant-" not in captured(tmp_path, record("Use sk-ant-api03-" + "a1B2" * 20 + " for this.", **TIMER))


@pytest.mark.parametrize("older", [
    [record("The user asked never to push on Fridays.", isCompactSummary=True), record("From Willow (agent manager). Go on.", 1)],
    [record("Archductor recovered this chat because the previous Codex native thread could not be resumed.\n\n- received: never push on fridays\n\n"
            "Current user message:\nFrom Willow (agent manager). Go on.", 1)],
])
def test_an_older_rule_repeated_above_a_managers_message_is_not_the_managers(tmp_path, older):
    text = captured(tmp_path, *older, record("Going on.", 2, "assistant"))
    [fact] = credited([{"text": "The owner never wants pushes on Fridays.", "topic": "owner:push-days"}], text)
    assert fact == {"text": "According to a conversation with Willow, the owner never wants pushes on Fridays.", "topic": None}
