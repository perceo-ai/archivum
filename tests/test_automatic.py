import httpx
import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending
from archivum_v2.automatic import is_automatic
from archivum_v2.memory import Memory

WATCH = ("[Archductor watch] Your monitored chats changed:\n- garden-app · chat \"Fix the tide view\" (#12) finished its turn\n"
         "- garden-app · chat \"Review\" (#14) is waiting for input\n"
         "Read what happened (`archductor chat <workspace> --thread <id> --tail 3`), act if something needs nudging, and tell me briefly what matters.")
TARGETS = ("[Archductor watch] Your targets changed. You now monitor:\n- workspace garden-app (all chats)\n"
           "Take a quick look at their current state and tell me briefly where each stands.")
SCHEDULED = "Scheduled update: check the monitored chats.\nIf nothing changed, say so in one line."


def turn(*messages):
    return "\n".join(f"[2026-03-04T09:0{index}:00.000Z] {role}: {text}" for index, (role, text) in enumerate(messages))


def automatic(opening=WATCH):
    return turn(("user", opening), ("assistant", "The tide view is fixed."))


@pytest.mark.parametrize("opening", [WATCH, TARGETS, SCHEDULED])
def test_known_automatic_messages_are_recognised(opening):
    assert is_automatic(automatic(opening))
    assert is_automatic(turn(("user", opening)))
    assert is_automatic(turn(("user", opening), ("assistant", "One."), ("user", WATCH), ("assistant", "Two.")))


@pytest.mark.parametrize("text", [
    turn(("user", "Paint the garden app green."), ("assistant", "Done.")),
    turn(("user", WATCH), ("assistant", "Fixed."), ("user", "Thanks. Use basalt from now on."), ("assistant", "Noted.")),
    turn(("user", "Use basalt."), ("assistant", "Noted."), ("user", WATCH), ("assistant", "Fixed.")),
    automatic(WATCH + "\nAlso move the tide app to basalt."),
    automatic(WATCH + " Also move the tide app to basalt."),
    automatic("Look at this:\n" + WATCH),
    automatic('Why do I get "[Archductor watch] Your monitored chats changed:"?'),
    automatic("[Archductor watch] Please move the tide app to basalt."),
    automatic(WATCH.replace("tell me briefly what matters", "tell me everything")),
    automatic(WATCH[:120] + " …[cut]"),
    automatic("The scheduled update: is it on?"),
    automatic("Archductor was updated and restarted. Continue where you stopped."),
    automatic("The Archductor update is done. Move the tide app to basalt."),
    automatic(WATCH) + "\nuser: a message without a time",
    turn(("assistant", "The rest of a long turn."), ("user", WATCH)),
    turn(("assistant", "The rest of a long turn.")),
    "no messages at all", WATCH, "",
])
def test_anything_else_is_read(text):
    assert not is_automatic(text)


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


def model(seen):
    return lambda text, candidates: seen.append(text) or [{"text": f"Fact {len(seen)}", "topic": None}]


def test_an_automatic_turn_is_stored_but_not_read(memory):
    skipped = memory.capture("claude", "watch", automatic())
    typed = memory.capture("claude", "typed", turn(("user", "Use basalt."), ("assistant", "Noted.")))
    seen = []
    process_pending(memory, model(seen), skip_automatic=True)
    assert seen == [memory.source(typed)["text"]]
    assert memory.source(skipped)["text"] == automatic()
    assert memory.pending() == []
    assert {source["id"]: source["skipped"] for source in memory.sources()} == {skipped: 1, typed: 0}


def test_without_the_setting_every_turn_is_read(memory):
    memory.capture("claude", "watch", automatic())
    seen = []
    process_pending(memory, model(seen))
    assert seen == [automatic()] and memory.sources()[0]["skipped"] == 0


def test_only_private_session_turns_are_skipped(memory):
    memory.capture("claude", "company", automatic(), "company")
    memory.capture("claude", "note", automatic(), kind="manual")
    seen = []
    process_pending(memory, model(seen), company_provider_approved=True, skip_automatic=True)
    assert len(seen) == 2


def test_skipped_turns_can_be_read_later_a_few_at_a_time(memory):
    ids = [memory.capture("claude", f"watch/{number}", automatic(f"Scheduled update: number {number}.")) for number in range(3)]
    seen = []
    process_pending(memory, model(seen), skip_automatic=True)
    assert seen == []
    assert memory.read_skipped(2) == {"queued": 2, "left": 1}
    process_pending(memory, model(seen), skip_automatic=True)  # the setting is still on: they are read, not skipped again
    assert seen == [memory.source(source)["text"] for source in ids[:2]]
    assert [fact["source_id"] for fact in reversed(memory.history())] == ids[:2]
    assert memory.read_skipped(20) == {"queued": 1, "left": 0}
    process_pending(memory, model(seen), skip_automatic=True)
    assert len(seen) == 3 and memory.read_skipped(20) == {"queued": 0, "left": 0}
    assert {source["skipped"] for source in memory.sources()} == {0}


def test_a_turn_that_was_begun_is_finished(memory):
    source = memory.capture("claude", "watch", automatic())
    memory.apply(source, [], processed=10)
    seen = []
    process_pending(memory, model(seen), skip_automatic=True)
    assert seen == [automatic()[10:]]


def test_skipping_needs_no_answering_model(memory):
    source = memory.capture("claude", "watch", automatic())

    def down(text, candidates):
        raise httpx.ConnectError("down")

    process_pending(memory, down, skip_automatic=True)
    assert memory.source_status(source) == "done"


def test_deleting_a_skipped_turn_leaves_no_mark(memory):
    source = memory.capture("claude", "watch", automatic())
    process_pending(memory, model([]), skip_automatic=True)
    memory.delete_source(source)
    assert memory.read_skipped(20) == {"queued": 0, "left": 0}
    with memory.connect() as database:
        assert database.execute("SELECT count(*) FROM skipped_sources").fetchone()[0] == 0


def test_only_the_owner_can_have_skipped_turns_read(memory):
    owner, agent = memory.issue_client("owner", "owner")["token"], memory.issue_client("mac claude", "agent")["token"]
    memory.capture("claude", "watch", automatic())
    process_pending(memory, model([]), skip_automatic=True)
    url = "/v1/sources/read-skipped"
    with TestClient(create_app(memory, model([]), worker=False)) as client:
        assert client.post(url).status_code == 401
        assert client.post(url, headers={"Authorization": f"Bearer {agent}"}).status_code == 403
        assert client.post(url + "?limit=0", headers={"Authorization": f"Bearer {owner}"}).status_code == 422
        assert client.post(url, headers={"Authorization": f"Bearer {owner}"}).json() == {"queued": 1, "left": 0}
    assert len(memory.pending()) == 1


def test_the_setting_is_off_unless_it_is_1(memory, monkeypatch):
    from archivum_v2 import api
    seen = {}
    monkeypatch.setattr(api, "create_app", lambda *args, **settings: seen.update(settings))
    for name in ("ARCHIVUM_LLM_BASE_URL", "ARCHIVUM_LLM_API_KEY", "ARCHIVUM_LLM_MODEL"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("ARCHIVUM_DB", str(memory.path))
    monkeypatch.delenv("ARCHIVUM_SKIP_AUTOMATIC", raising=False)
    for value, on in ((None, False), ("0", False), ("1", True)):
        if value is not None:
            monkeypatch.setenv("ARCHIVUM_SKIP_AUTOMATIC", value)
        api.create_default_app()
        assert seen["skip_automatic"] is on


def test_the_worker_passes_the_setting_on(memory):
    from archivum_v2.api import worker_cycle
    source = memory.capture("claude", "watch", automatic())
    seen = []
    worker_cycle(memory, model(seen), skip_automatic=True)
    assert seen == [] and memory.source_status(source) == "done"


def test_long_texts_are_checked_quickly():
    import time
    started = time.monotonic()
    assert not is_automatic(automatic(WATCH[:-1].replace("Read what", "- line\n" * 100000 + "Read what")))
    assert not is_automatic(turn(("user", "Scheduled update: " + "[user: " * 100000), ("user", "typed")))
    assert time.monotonic() - started < 2
