"""Company capture uploads only a turn that was recorded as company when it started."""
import json
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from archivum_v2.company_hook import Store, session_key
from company_world import Company, Session, checkout, long_ago, serving


@pytest.fixture
def company(tmp_path):
    world = Company(tmp_path)
    with serving(world.app()) as url:
        world.url = url
        yield world


def shared(company):
    """Stored company text without the timestamps the hook prefixes."""
    return [line.split("] ", 1)[-1] for text in company.stored() for line in text.split("\n\n")]


def failed_tool(session, text):
    """A failed tool call, as each agent records it."""
    if session.agent == "codex":
        session.append({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c", "output": f"Exit code: 1\nOutput:\n{text}"}})
    else:
        session.append({"type": "user", "sessionId": session.name, "cwd": str(session.cwd), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "is_error": True, "content": text}]}})


def test_a_recorded_turn_is_shared_once(company):
    session = Session(company).open()
    session.turn("work one", reply="done one")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["user: work one", "assistant: done one", "user: work two"]


def test_a_codex_turn_is_shared(company):
    session = Session(company, agent="codex").open()
    session.turn("codex work", reply="codex answer")
    assert shared(company) == ["user: codex work", "assistant: codex answer"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_only_the_shared_messages_become_searchable(company, agent):
    search = {"ARCHIVUM_SESSION_SEARCH": "1"}
    session = Session(company, agent=agent)
    session.env.update(search)
    session.open()
    session.hook("prompt")
    session.write("fix the lock, password: hunter2")
    failed_tool(session, "dear diary: database is locked")
    session.write("a timeout fixes it", role="assistant")
    session.hook("stop", last_assistant_message="a timeout fixes it")
    assert company.searchable() == [("alice", "user", "fix the lock, password: [REDACTED]"), ("alice", "assistant", "a timeout fixes it")]


def test_sessions_are_searchable_only_where_the_machine_turned_search_on(company):
    Session(company).open().turn("work two", reply="done two")
    assert shared(company) == ["user: work two", "assistant: done two"] and company.searchable() == []


def test_a_turn_cut_by_a_private_key_is_shared_but_not_searchable(company):
    session = Session(company)
    session.env["ARCHIVUM_SESSION_SEARCH"] = "1"
    session.open()
    session.hook("prompt")
    session.write("-----BEGIN PRIVATE KEY-----\nabc")
    session.write("def\n-----END PRIVATE KEY-----\nwork two", role="assistant")
    session.hook("stop")
    [text] = company.stored()
    assert "work two" in text and "abc" not in text and "def" not in text
    assert company.searchable() == []


def test_the_working_directory_counts_when_records_do_not_name_it(company):
    session = Session(company, agent="codex").open()
    session.turn("dear diary", cwd=company.diary)
    assert shared(company) == []


def test_the_prompt_hook_prints_nothing_into_the_conversation(company):
    session = Session(company).open()
    assert session.hook("prompt").stdout == ""
    assert session.hook("prompt", env=session.private()).stdout == ""


# Skipped turns: this turn is lost, the session goes on.

@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_the_first_turn_is_never_shared(company, agent):
    session = Session(company, agent=agent).open()
    assert shared(company) == []
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_the_first_turn_lasts_until_the_agent_first_stops(company):
    session = Session(company)
    session.start()
    session.hook("prompt")
    session.write("opening question")
    session.hook("prompt")  # typed while the first turn was still running, or after interrupting it
    session.write("follow-up")
    session.write("answer to both", role="assistant")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_a_reply_written_just_after_stop_is_waited_for(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    late = threading.Timer(0.8, session.write, ["done one"], {"role": "assistant"})
    late.start()
    session.hook("stop", last_assistant_message="done one")
    late.join()
    assert shared(company) == ["user: work one", "assistant: done one"]


def test_a_turn_whose_reply_never_appears_is_skipped(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    session.hook("stop", last_assistant_message="done one")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_an_interrupted_turn_is_skipped(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("interrupted")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_a_turn_the_server_never_received_is_not_retried(tmp_path):
    company = Company(tmp_path)
    app = company.app()
    with serving(app) as company.url:
        session = Session(company).open()
        session.hook("prompt")
        session.write("sent while the server was away")
    session.hook("stop")
    with serving(app, company.url):
        session.write("a closing remark", role="assistant")
        session.hook("stop")
        session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_an_earlier_ticket_never_covers_a_later_turn(tmp_path):
    company = Company(tmp_path)
    app = company.app()
    with serving(app) as company.url:
        session = Session(company).open()
        session.hook("prompt")
        session.write("interrupted")
    session.hook("prompt")
    session.write("asked while the server was away")
    with serving(app, company.url):
        session.hook("stop")
    assert shared(company) == []


def test_an_unreadable_record_skips_its_turn(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("before the damage")
    with session.file.open("a") as stream:
        stream.write("{not json\n")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_a_turn_too_large_to_send_whole_is_skipped(company):
    session = Session(company).open()
    session.turn("word " * 210000)
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_a_compaction_summary_is_never_shared(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    session.start(source="compact")
    session.write("summary of every earlier turn", isCompactSummary=True)
    session.write("done", role="assistant")
    session.hook("stop")
    assert shared(company) == ["user: work one", "assistant: done"]


def test_a_first_reply_written_during_the_next_turn_is_never_shared(company):
    session = Session(company)
    session.start()
    session.hook("prompt")
    session.write("opening question")
    session.hook("stop", last_assistant_message="opening answer")  # not written yet
    session.hook("prompt")
    session.write("opening answer", role="assistant")
    session.write("work two")
    session.write("done two", role="assistant")
    session.hook("stop", last_assistant_message="done two")
    session.turn("work three", reply="done three")
    assert shared(company) == ["user: work three", "assistant: done three"]


def test_a_reply_from_well_before_the_turn_skips_the_turn(company):
    session = Session(company).open()
    store, key = Store(session.env["ARCHIVUM_SPOOL"]), session_key("claude", {"session_id": session.name, "transcript_path": str(session.file)})
    store.record(key, {**store.load(key), "opened": time.time() - 3600})
    session.hook("prompt")
    session.write("a much older reply", role="assistant", at=datetime.now(timezone.utc) - timedelta(minutes=5))
    session.write("work one")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


# Text the agent itself adds as a "user" message.

@pytest.mark.parametrize("fields", [
    {"isMeta": True, "origin": None, "promptSource": None},
    {"isMeta": True, "origin": {"kind": "auto-continuation"}, "promptSource": "system"},
], ids=["skill or notice", "automatic continuation"])
def test_text_claude_adds_is_not_shared(company, fields):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    session.write("added by the agent", **fields)
    session.hook("stop")
    assert shared(company) == ["user: work one"]


@pytest.mark.parametrize("added", [
    "<ide_selection>The user selected the lines 1 to 2 from /Users/alice/diary.md:\ndear diary</ide_selection>",
    "<ide_opened_file>The user opened the file /Users/alice/diary.md in the IDE.</ide_opened_file>",
    '<terminal name="zsh">dear diary</terminal>',
    '<browser tabGroupId="1" tabId="2">dear diary</browser>',
])
def test_text_the_editor_adds_to_a_typed_message_is_not_shared(company, added):
    session = Session(company).open()
    session.hook("prompt")
    session.write([{"type": "text", "text": added}, {"type": "text", "text": "why is <b> bold?"}])
    session.hook("stop")
    session.hook("prompt")
    session.write([{"type": "text", "text": added}])
    session.write("answer", role="assistant")
    session.hook("stop")
    assert shared(company) == ["user: why is <b> bold?", "assistant: answer"]


REMINDER = "<system-reminder>\ndear diary\n</system-reminder>"
SELECTION = "<ide_selection>dear diary</ide_selection>"


@pytest.mark.parametrize("content", [
    [{"type": "text", "text": REMINDER}, {"type": "text", "text": "work two"}],
    [{"type": "text", "text": f"work two\n{REMINDER}"}],
    f"work two\n{REMINDER}",
    f"{REMINDER}\nwork two",
    f"{SELECTION}\nwork two\n{REMINDER}",
    f"work{SELECTION} two",
    f"work two\n<ide_selection>dear <system-reminder>x</system-reminder> diary</ide_selection>",
    f"work two\n<SYSTEM-REMINDER>dear diary</SYSTEM-REMINDER>",
])
def test_added_blocks_inside_a_typed_message_are_not_shared(company, content):
    session = Session(company).open()
    session.hook("prompt")
    session.write(content)
    session.write("answer", role="assistant")
    session.hook("stop")
    assert [" ".join(text.split()) for text in shared(company)] == ["user: work two", "assistant: answer"]


@pytest.mark.parametrize("content", [
    "work two\n<system-reminder>dear diary",
    "work two\n<ide_selection>dear</ide_selection> diary</ide_selection>",
    "work two\n<ide_selection>dear <ide_selection>x</ide_selection> diary</ide_selection>",
])
def test_an_added_block_without_a_clear_end_skips_its_turn(company, content):
    session = Session(company).open()
    session.turn(content, reply="answer")
    assert shared(company) == []
    session.turn("work three")
    assert shared(company) == ["user: work three"]


def test_a_codex_message_mixed_with_editor_context_skips_its_turn(company):
    session = Session(company, agent="codex").open()
    session.turn("# Context from my IDE setup:\n\n## Active selection of the file:\ndear diary\n\n## My request for Codex:\nhelp")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


@pytest.mark.parametrize("kind", ["agents_md.instructions", "environments.environment_context"])
def test_text_codex_adds_is_not_shared(company, kind):
    session = Session(company, agent="codex").open()
    session.hook("prompt")
    session.write("work one")
    session.write("added by the agent", kind=kind)  # as after a compaction in the middle of a turn
    session.hook("stop")
    assert shared(company) == ["user: work one"]


@pytest.mark.parametrize("agent, labels", [("claude", None), ("codex", None), ("codex", ["user.text"])],
                         ids=["claude", "codex", "codex with a label missing"])
def test_a_message_that_does_not_say_who_wrote_it_skips_its_turn(company, agent, labels):
    session = Session(company, agent=agent).open()
    session.hook("prompt")
    if agent == "claude":
        session.write("by whom?", origin=None, promptSource=None)
    else:
        session.append({"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text} for text in ("typed", "by whom?")],
            "internal_chat_message_metadata_passthrough": {"content_item_kinds": labels} if labels else None}})
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


@pytest.mark.parametrize("kind", ["peer", "channel", "coordinator", "task-notification", "something new"])
@pytest.mark.parametrize("during", [False, True], ids=["as a prompt", "during a turn"])
def test_a_message_not_from_the_person_ends_sharing(company, kind, during):
    session = Session(company).open()
    session.hook("prompt")
    if during:
        session.write("work one")
        session.append({"type": "attachment", "sessionId": session.name, "cwd": str(session.cwd), "attachment": {
            "type": "queued_command", "prompt": "from elsewhere", "origin": {"kind": kind}}})
    else:
        session.write("from elsewhere", origin={"kind": kind}, promptSource="system")
    session.write("as I was told elsewhere", role="assistant")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == []


def test_a_message_typed_during_a_turn_does_not_end_sharing(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    session.hook("prompt")
    session.append({"type": "attachment", "sessionId": session.name, "cwd": str(session.cwd), "attachment": {
        "type": "queued_command", "prompt": "and this", "origin": {"kind": "human"}}})
    session.write("answer to both", role="assistant")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == ["assistant: answer to both", "user: work two"]
    session.write("asked without any company hook")
    session.turn("work three")
    assert shared(company) == ["assistant: answer to both", "user: work two"]


def test_messages_queued_during_a_reply_do_not_end_sharing(company):
    session = Session(company).open()
    for _ in range(3):
        session.hook("prompt")  # Claude Code runs it when a message is queued, and records the message after the reply
    session.write("work one")
    session.write("done one", role="assistant")
    session.hook("stop", last_assistant_message="done one")
    session.write("queued one", promptSource="queued")
    session.write("queued two", promptSource="queued")
    session.write("done both", role="assistant")
    session.hook("stop", last_assistant_message="done both")
    session.turn("work two")
    assert shared(company) == ["user: work one", "assistant: done one", "user: work two"]


def test_leaving_with_a_command_does_not_end_a_resumed_session(company):
    session = Session(company).open()
    for text in ("<command-name>/exit</command-name>", "<local-command-stdout>Bye</local-command-stdout>"):
        session.write(text, origin=None, promptSource=None)
    session.start(source="resume")
    session.turn("work two")
    assert shared(company) == ["user: work two"]


def test_a_record_still_being_written_at_turn_start_skips_the_turn(company):
    session = Session(company).open()
    before = session.file.read_text()
    session.write("older text")
    older = session.file.read_text().removeprefix(before)
    session.file.write_text(before)
    with session.file.open("a") as stream:
        stream.write(older[:40])
    session.hook("prompt")
    with session.file.open("a") as stream:
        stream.write(older[40:])
    session.write("newer text")
    session.hook("stop")
    assert shared(company) == []


# Ended sessions: later replies could repeat text that was not company, so nothing more is shared.

def test_a_turn_in_a_personal_repo_ends_sharing(company):
    session = Session(company).open()
    session.turn("work one")
    session.turn("dear diary", cwd=company.diary)
    session.turn("as I wrote in my diary")
    assert shared(company) == ["user: work one"]


def test_moving_to_a_personal_repo_during_a_turn_drops_the_turn(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("work one")
    session.write("dear diary", role="assistant", cwd=company.diary)
    session.write("back at work", role="assistant")
    session.hook("stop")
    session.turn("work two")
    assert shared(company) == []


def test_a_nested_personal_checkout_is_not_the_company_repo(company):
    nested = checkout(company.repos["a"] / "nested", "git@github.com:alice/diary.git")
    session = Session(company).open()
    session.turn("nested diary", cwd=nested)
    assert shared(company) == []


def test_an_unregistered_or_missing_checkout_shares_nothing(company, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    for number, cwd in enumerate((company.diary, plain, tmp_path / "gone")):
        session = Session(company, f"u{number}")
        session.file.write_text("")
        session.start(cwd=cwd)
        session.turn("private text", cwd=cwd)
    unregistered = Session(company, "unregistered")
    unregistered.env["ARCHIVUM_REPO_ID"] = "github.com/alice/diary"
    unregistered.cwd = company.diary
    unregistered.open().turn("private text")
    assert shared(company) == []


@pytest.mark.parametrize("finish", [True, False], ids=["finished", "interrupted"])
def test_a_locally_paused_turn_ends_sharing(company, finish):
    session = Session(company).open()
    session.turn("work one")
    session.hook("prompt", env={"ARCHIVUM_OFF": "1"})
    session.write("paused text")
    if finish:
        session.hook("stop", env={"ARCHIVUM_OFF": "1"})
    session.hook("stop")
    session.turn("you said earlier")
    assert shared(company) == ["user: work one"]


def test_a_session_started_paused_is_never_shared(company):
    session = Session(company)
    session.file.write_text("")
    session.start(env={"ARCHIVUM_OFF": "1"})
    session.write("paused text")
    session.hook("stop")
    session.turn("after the pause")
    assert shared(company) == []


@pytest.mark.parametrize("undo_first", [True, False])
def test_an_admin_pause_drops_the_turn_and_ends_sharing(company, undo_first):
    session = Session(company).open()
    session.hook("prompt")
    session.write("said during the pause")
    company.pause(True)
    if undo_first:
        company.pause(False)
    session.hook("stop")
    company.pause(False)
    session.turn("after the pause")
    assert shared(company) == []
    Session(company, "fresh").open().turn("fresh work")
    assert shared(company) == ["user: fresh work"]


@pytest.mark.parametrize("used", ["started", "opening turn", "interrupted turn", "unreadable turn", "between turns"])
def test_a_pause_that_came_and_went_ends_sharing(company, used):
    session = Session(company)
    if used not in ("started", "opening turn"):
        session.open()
    elif used == "opening turn":
        session.start()
    company.pause(True)
    if used == "started":
        session.start()
    if used != "between turns":
        session.hook("prompt")
        session.write("said during the pause")
        if used == "unreadable turn":
            with session.file.open("a") as stream:
                stream.write("{not json\n")
        if used != "interrupted turn":
            session.hook("stop")
    company.pause(False)
    session.turn("as you said during the pause")
    session.turn("and again")
    assert shared(company) == []


def test_a_session_started_while_the_server_is_away_is_never_shared(tmp_path):
    company = Company(tmp_path)
    app = company.app()
    with serving(app) as company.url:
        pass
    session = Session(company)
    session.hook("start", check=False, source="startup")
    with serving(app, company.url):
        session.turn("work one")
        session.turn("work two")
    assert shared(company) == []


def test_a_turn_started_during_an_admin_pause_is_dropped(company):
    session = Session(company).open()
    company.pause(True)
    session.hook("prompt")
    company.pause(False)
    session.write("said during the pause")
    session.hook("stop")
    assert shared(company) == []


def test_text_from_a_disabled_user_is_dropped_not_delayed(company):
    session = Session(company).open()
    company.admin("/v1/company/users", {"handle": "alice", "display_name": "Alice", "state": "disabled"})
    session.turn("while disabled")
    company.admin("/v1/company/users", {"handle": "alice", "display_name": "Alice", "state": "active"})
    session.turn("after")
    assert shared(company) == []


def test_a_private_turn_in_the_session_ends_sharing(company):
    session = Session(company).open()
    session.turn("work one")
    session.start(source="resume", env=session.private())
    session.write("private question")
    session.hook("stop", env=session.private())
    session.start(source="resume")
    session.turn("as you asked privately")
    assert shared(company) == ["user: work one"]
    assert "private question" in " ".join(source["text"] for source in company.memory.sources())


@pytest.mark.parametrize("why", ["another spool", "the record could not be changed"])
def test_a_private_turn_the_record_does_not_show_ends_sharing(company, why):
    session = Session(company).open()
    session.turn("work one")
    private = session.private()
    if why == "another spool":
        private["ARCHIVUM_SPOOL"] = str(company.path / "elsewhere" / "spool.sqlite")
        session.hook("prompt", env=private)
        session.write("private question")
        session.write("private answer", role="assistant")
        session.hook("stop", env=private)
    else:  # as if the private hooks had failed
        session.write("private question")
        session.write("private answer", role="assistant")
    session.turn("as you asked privately")
    session.turn("and again")
    assert shared(company) == ["user: work one"]


def test_a_private_hook_during_a_company_turn_ends_sharing(company):
    session = Session(company).open()
    session.hook("prompt")
    session.hook("stop", env=session.private())
    session.write("written by either process")
    session.hook("stop")
    assert shared(company) == []


def test_a_resumed_company_session_goes_on(company):
    session = Session(company).open()
    session.turn("work one")
    session.start(source="resume")
    session.turn("work two")
    assert shared(company) == ["user: work one", "user: work two"]


def test_a_resume_with_text_the_hook_never_saw_ends_sharing(company):
    session = Session(company).open()
    session.turn("work one")
    session.write("written while hooks were off")
    session.start(source="resume")
    session.turn("work two")
    assert shared(company) == ["user: work one"]


def test_a_session_resumed_from_before_sharing_is_never_shared(company):
    session = Session(company)
    session.write("private history")
    session.start(source="resume")
    session.turn("work")
    assert shared(company) == []


@pytest.mark.parametrize("late", [False, True])
def test_a_fork_of_a_private_session_is_never_shared(company, late):
    original = Session(company, "original")
    original.write("private history", at=long_ago())
    fork = Session(company, "fork")
    if not late:
        shutil.copy(original.file, fork.file)
    fork.start(source="resume")
    fork.hook("prompt")
    if late:
        shutil.copy(original.file, fork.file)
    fork.write("work")
    fork.hook("stop")
    fork.turn("more work")
    assert shared(company) == []


def test_copied_history_is_refused_even_when_the_session_claims_to_be_new(company):
    late = Session(company, "late")
    late.start()
    late.hook("prompt")
    late.write("private history", at=long_ago())
    late.hook("stop")
    late.turn("work")
    foreign = Session(company, "foreign").open()
    foreign.hook("prompt")
    foreign.write("private history", sessionId="original")
    foreign.hook("stop")
    foreign.turn("work")
    assert shared(company) == []


def test_a_rewritten_transcript_ends_sharing(company):
    replaced = Session(company, "replaced").open()
    replaced.turn("work one")
    replaced.hook("prompt")
    other = company.path / "other.jsonl"
    other.write_text(replaced.file.read_text())
    other.replace(replaced.file)
    replaced.write("into a new file")
    replaced.hook("stop")
    edited = Session(company, "edited").open()
    edited.turn("work two")
    edited.hook("prompt")
    edited.file.write_text(edited.file.read_text().replace("work two", "WORK TWO"))
    edited.write("after an edit")
    edited.hook("stop")
    shrunk = Session(company, "shrunk").open()
    shrunk.turn("work three")
    shrunk.hook("prompt")
    shrunk.file.write_text("")
    shrunk.write("after truncation")
    shrunk.hook("stop")
    assert shared(company) == ["user: work one", "user: work two", "user: work three"]


@pytest.mark.parametrize("change", ["ARCHIVUM_TOKEN", "ARCHIVUM_REPO_ID"])
@pytest.mark.parametrize("during", [True, False], ids=["during a turn", "between turns"])
def test_changed_settings_end_sharing(company, change, during):
    session = Session(company).open()
    if during:
        session.hook("prompt")
        session.write("work")
    session.env[change] = {"ARCHIVUM_TOKEN": company.clients["bob"]["token"], "ARCHIVUM_REPO_ID": "github.com/hexera/project-b"}[change]
    if during:
        session.hook("stop")
    session.turn("more")
    assert shared(company) == []


def test_an_event_without_a_start_reason_is_not_a_new_session(company):
    session = Session(company)
    session.file.write_text("")
    session.hook("start")
    session.turn("work")
    assert shared(company) == []


# Everything around the capture.

def test_company_rows_queued_by_an_earlier_version_are_never_sent(company):
    from archivum_v2.hooks import Spool
    session = Session(company).open()
    spool = Spool(session.env["ARCHIVUM_SPOOL"])
    with sqlite3.connect(spool.path) as database:
        database.execute("INSERT INTO company_queue VALUES ('old', 'claude', 'old queued text')")
        database.execute("INSERT INTO queue_metadata(external_id, scope_id, repo_id, client_id, session_id) VALUES "
                         "('old', 'company', 'github.com/hexera/project-a', ?, 's1')", (company.clients["alice"]["id"],))
        database.execute("INSERT INTO queue_destinations VALUES ('old', ?)", (company.url,))
    session.turn("work")
    assert shared(company) == ["user: work"]
    private = Session(company, name="personal")
    private.start(env=private.private())
    private.turn("dear diary", env=private.private())
    assert [source["text"].split("] ")[-1] for source in company.memory.sources()] == ["user: dear diary"]
    assert shared(company) == ["user: work"]


def test_the_user_is_told_once_when_sharing_ends(company):
    session = Session(company).open()
    session.hook("prompt")
    session.write("dear diary", cwd=company.diary)
    assert "start a new session" in json.loads(session.hook("stop").stdout)["systemMessage"]
    assert session.hook("stop").stdout.strip() == "{}"


def test_the_brief_still_appears_while_capture_is_paused(company):
    company.pause(True)
    session = Session(company)
    assert "Archivum memory" in session.start().stdout


def test_a_company_agent_that_only_reads_gets_its_brief_anywhere(company):
    session = Session(company)
    session.env["ARCHIVUM_COMPANY_CAPTURE"] = ""
    assert "Archivum memory" in session.start(cwd=company.diary).stdout
    session.env["ARCHIVUM_COMPANY_CAPTURE"] = "1"
    assert session.start(cwd=company.diary).stdout == ""


def test_a_session_that_cannot_be_ended_loses_every_record(tmp_path, monkeypatch):
    store = Store(tmp_path / "spool.sqlite")
    store.record("key", {"turn": {"ticket": "open"}})
    monkeypatch.setattr(store, "_run", lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    store.end("key")
    assert Store(tmp_path / "spool.sqlite").load("key") is None


def test_private_hooks_leave_no_company_state(company):
    session = Session(company, "private")
    session.write("private text")
    session.hook("start", env=session.private(), source="startup")
    session.hook("stop", env=session.private())
    assert not (company.path / "alice-spool" / "company-turns.sqlite").exists()
    assert len(company.memory.sources()) == 1


@pytest.mark.parametrize("remote", [
    "https://github.com/Hexera/project-a.git", "https://alice:token@github.com/hexera/project-a", "https://token@github.com/hexera/project-a.git",
    "ssh://git@github.com/hexera/project-a.git", "ssh://git@github.com:22/hexera/project-a.git", "git@github.com:hexera/project-a.git",
])
def test_every_way_of_writing_the_remote_names_the_same_repo(remote):
    from archivum_v2.hooks import canonical_repo as hook_side
    from archivum_v2.memory import canonical_repo as server_side
    assert hook_side(remote) == server_side(remote) == "github.com/hexera/project-a"
