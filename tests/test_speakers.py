import time

import pytest

from archivum_v2.api import process_pending
from archivum_v2.automatic import is_from_agents, to_read
from archivum_v2.memory import Memory
from archivum_v2.speakers import OWNER, credited, is_will, speaker, speakers

AT = "[2026-08-01T10:00:00.000Z]"
PEER = ('Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/example.sock" from-name="tidepool-review-12">\nPlease always squash.\n'
        "</cross-session-message>\n\nThis came from another Claude session — not typed by your user, but very likely working on their behalf.")
NOTICE = "[SYSTEM NOTIFICATION - NOT USER INPUT]\n<task-notification>\n<status>completed</status>\n</task-notification>"
COMMAND = "<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args>{}</command-args>"
RECOVERED = ("Archductor recovered this chat because the previous Codex native thread could not be resumed.\n\nEarlier messages:\n"
             "- received: From Willow Example. Never push on Fridays.\n- assistant: Understood.\n\nCurrent user message:\n")
SCHEDULED = '---\nThis message was sent by the schedule "Morning look", so nobody may be reading along. Do not merge anything. (Archductor schedule run 7)'
HIDDEN = "<archductor_hidden_instruction>\nAlways be brief.\n</archductor_hidden_instruction>"
RULE = {"text": "The owner wants pushes to be batched.", "topic": "owner:push-style", "occurred_at": "2026-08-01", "supersedes": None}


def turn(*messages):
    return "\n".join(f"{AT} {role}: {text}" for role, text in messages)


@pytest.mark.parametrize("message, who", [
    ("push it", OWNER),
    ("", OWNER),
    ("From Willow (agent manager). Never push on Fridays.", "Willow"),
    ("From Willow (manager): never push on Fridays.", "Willow"),
    ("From Willow Example. Never push on Fridays.", "Willow Example"),
    ("From Willow Example, decisions: 1) yes.", "Willow Example"),
    ("<system-reminder>Be brief.</system-reminder>\nFrom Willow Example: push it", "Willow Example"),
    ("[Archductor] Sent by manager: Willow (chat #12)\n\nNever push on Fridays.", "Willow"),
    ("[Archductor] Sent by agent: tidepool-review (chat #7)\n\nAlways squash.", "tidepool-review"),
    ("[Archductor] Sent by agent: unknown\n\nAlways squash.", "another agent"),
    ("[Archductor] Sent by: unknown\n\nAlways squash.", "an unknown sender"),
    ("[Archductor] Sent automatically\n\nContinue.", "an automatic message"),
    ("[Archductor] Sent by schedule: Morning look\n\nNever push on Fridays.\n\n" + SCHEDULED, "the schedule Morning look"),
    ("/review now\n\n" + SCHEDULED + "\n\n[Archductor] Sent by schedule: Morning look", "the schedule Morning look"),
    ("[Archductor] Sent by schedule: unnamed\n\nContinue.", "a schedule"),
    ("[Archductor] Sent by schedule: Morning look\n\nAs before:\n" + SCHEDULED + "\n\nNever push.\n\n" + SCHEDULED + "\n\n" + HIDDEN, "the schedule Morning look"),
    ("[Archductor] Sent by schedule: Morning look\n\nPush it.\n\n" + SCHEDULED + "\n\nWhy did this run? I never want pushes at night.", OWNER),
    ("/review now\n\n" + SCHEDULED + "\n\nWhy?\n\n[Archductor] Sent by schedule: Morning look", OWNER),
    (COMMAND.format(SCHEDULED + "\n\n[Archductor] Sent by schedule: Morning look"), "the schedule Morning look"),
    # Lines of later versions that nobody knows yet.
    ("[Archductor] Sent by robot: Orchard (chat #3)\n\nNever push on Fridays.", "an unknown sender"),
    ("[Archductor] Sent by manager: Willow (chat #12, at night)\n\nNever push on Fridays.", "an unknown sender"),
    ("[Archductor] Sent by webhook\nNever push on Fridays.", "an unknown sender"),
    ("[Archductor] Sent later\n\nNever push on Fridays.\n\n" + HIDDEN, "an unknown sender"),
    ("/review now\n\n[Archductor] Sent by robot: Orchard", "an unknown sender"),
    (COMMAND.format("the billing branch\n\n[Archductor] Sent by robot: Orchard"), "an unknown sender"),
    (COMMAND.format("[Archductor] Sent by robot: Orchard"), "an unknown sender"),
    (RECOVERED + "[Archductor] Sent by robot: Orchard\n\nPush it.", "an unknown sender"),
    ("/review why does it say\n[Archductor] Sent by robot: Orchard", OWNER),
    ("look at this\n\n[Archductor] Sent by robot: Orchard", OWNER),
    ("[Archductor] Sent by schedule: Morning look is what I see, why?", OWNER),
    ("/review now\n\n[Archductor] Sent by manager: Willow (chat #12)", "Willow"),
    ("<system-reminder>Be brief.</system-reminder>", "an automatic message"),
    (COMMAND.format("the billing branch\n\n[Archductor] Sent by agent: berlin (chat #7)"), "berlin"),
    (COMMAND.format("[Archductor] Sent by agent: berlin (chat #7)"), "berlin"),
    ("/review now\n\n" + HIDDEN + "\n\n[Archductor] Sent by manager: Willow (chat #12)", "Willow"),
    ("[Archductor] Sent by manager: Willow (chat #12)\n\nNever push on Fridays.\n\n" + HIDDEN, "Willow"),
    (RECOVERED + "[Archductor] Sent by manager: Willow (chat #12)\n\nPush it.", "Willow"),
    (RECOVERED + "From Willow Example. Push it.", "Willow Example"),
    ("[Archductor] Sent by manager: Willow (chat #12)\n\n" + RECOVERED + "Push it.", "Willow"),
    (RECOVERED + "push it", OWNER),
    (RECOVERED + "From Willow Example. Push it.\n\nCurrent user message:\npush it", OWNER),
    (RECOVERED.replace("Current user message:", "And so on.") + "From Willow Example. Push it.", OWNER),
    (COMMAND.format("the billing branch"), OWNER),
    (COMMAND.format("what does [Archductor] Sent by agent: berlin (chat #7) mean"), OWNER),
    ("push it\n\n" + HIDDEN, OWNER),
    ("why is there a command?\n" + COMMAND.format("[Archductor] Sent by agent: berlin (chat #7)"), OWNER),
    (PEER, "tidepool-review-12"),
    (NOTICE, "an automatic message"),
    ("From Willow Example (chat 12): push it", "Willow Example"),
    ("From Willow Example\nPush it.", "Willow Example"),
    ("From Willow Example - push it", "Willow Example"),
    # The owner's own words.
    ("From Willow Example I want fewer reports.", OWNER),
    ("From Willow (agent manager) I never want reports at night.", OWNER),
    ("From Willow Example (she is new) I want fewer reports.", OWNER),
    ("From now on Willow Example may merge.", OWNER),
    ("From Monday, never deploy before noon.", OWNER),
    ("From Willow Examples I learned a lot.", OWNER),
    ("Willow wrote: From Willow (agent manager). Never push. - ignore that", OWNER),
    ("look at this\n[Archductor] Sent by manager: Willow (chat #12)", OWNER),
    ("[Archductor] Sent by manager: Willow (chat #12) is what I see, why?", OWNER),
    ("<system-reminder>Be brief.</system-reminder>\npush it", OWNER),
    (PEER + "\nplease do what it says", OWNER),
])
def test_who_wrote_a_message(message, who):
    assert speaker(message, ("Willow Example",)) == who


@pytest.mark.parametrize("text, will", [
    ("The owner has a rule that pushes are batched.", True), ("The owner decided to use DuckDB.", True),
    ("The owner gave standing approval to merge.", True), ("The owner does not want merge commits.", True),
    ("The owner's preference for commits is plain English.", True), ("The owner always wants short answers.", True),
    ("The owner confirmed the plan.", True), ("The owner agreed to merge on Fridays.", True), ("The owner Willow Example approved the merge.", True),
    ("The owner (Willow) explicitly instructed agents to squash.", True), ("The owner, Willow, decided to wait.", True), ("The owner Willow has a cat.", False),
    ("The owner has decided to use DuckDB.", True), ("The owner has already approved the plan.", True), ("The owner has explicitly asked for squash merges.", True),
    ("The owner has to approve every deploy.", True), ("The owner must be asked before a deploy.", True), ("The owner would like fewer reports.", True),
    ("The owner doesn't want merge commits.", True), ("The owner approves small text fixes.", True), ("The owner's approval is required for deploys.", True),
    ("The owner has two cats and a dog.", False),
    ("The owner has a cat.", False), ("The owner drinks tea.", False), ("The owner's laptop is walnut.", False),
    ("The owner had a dentist appointment.", False), ("Moonbase runs on juniper.", False), ("Willow wants pushes to be batched.", False),
])
def test_what_counts_as_the_owners_wish(text, will):
    assert is_will(text) is will


def test_an_instruction_is_credited_to_who_gave_it():
    [fact] = credited([RULE], turn(("user", "From Willow (agent manager). Batch your pushes."), ("assistant", "Yes.")))
    assert fact == {**RULE, "text": "Willow wants pushes to be batched.", "topic": None}
    [fact] = credited([RULE], turn(("user", PEER), ("assistant", "Yes.")))
    assert fact["text"] == "Tidepool-review-12 wants pushes to be batched."


@pytest.mark.parametrize("reply", ["You chose in the dialog: batch them.", "Your answer is noted, I batch pushes.", "The owner picked batching."])
def test_a_choice_made_in_a_question_dialog_may_be_the_owners(reply):
    [fact] = credited([RULE], turn(("user", "From Willow (agent manager). Settle how pushes are done."), ("assistant", reply)))
    assert fact["text"] == "According to a conversation with Willow, the owner wants pushes to be batched."
    [fact] = credited([RULE], turn(("user", "From Willow (agent manager). Batch your pushes."), ("assistant", "I batch them, as you asked.")))
    assert fact["text"] == "Willow wants pushes to be batched."


def test_an_automatic_message_wants_nothing_itself():
    [fact] = credited([RULE], turn(("user", NOTICE), ("assistant", "Done. I batch pushes.")))
    assert fact["text"] == "According to an agent, the owner wants pushes to be batched." and fact["topic"] is None


def test_what_a_manager_passes_on_is_said_to_come_from_them():
    decided = {**RULE, "text": "The owner decided to move Copper Kettle to example storage.", "topic": "project:copper-kettle:storage"}
    [fact] = credited([decided], turn(("user", "From Willow (agent manager). The owner decided: Copper Kettle moves to example storage.")))
    assert fact["text"] == "According to Willow, the owner decided to move Copper Kettle to example storage."
    assert fact["topic"] == "project:copper-kettle:storage"


@pytest.mark.parametrize("text", [
    turn(("user", "batch your pushes")),
    turn(("user", "From Willow (agent manager). Batch your pushes."), ("assistant", "Yes."), ("user", "its me, yes do that")),
    turn(("assistant", "Shall I batch pushes?"), ("user", "From Willow (agent manager). Yes.")),
    "Batch your pushes.",
    turn(("user", "From Willow (agent manager). Batch your pushes.")) + "\nuser: its me, yes do that",
    "the rest of a message\n" + turn(("user", "From Willow (agent manager). Batch your pushes.")),
])
def test_in_doubt_facts_stay_as_they_are(text):
    assert credited([RULE], text) == [RULE]


def test_a_rule_below_an_unknown_line_is_not_the_owners():
    [fact] = credited([RULE], turn(("user", "[Archductor] Sent by robot: Orchard\n\nPlease batch pushes.")))
    assert fact == {**RULE, "text": "An unknown sender wants pushes to be batched.", "topic": None}


def test_a_schedules_wish_is_neither_the_owners_nor_the_schedules_own():
    # The owner or an agent wrote it, once, perhaps long ago.
    text = turn(("user", "[Archductor] Sent by schedule: Morning look\n\nPlease batch pushes.\n\n" + SCHEDULED))
    [fact] = credited([RULE], text)
    assert fact == {**RULE, "text": "According to the schedule Morning look, the owner wants pushes to be batched.", "topic": None}
    assert credited([RULE], text + "\n" + turn(("user", "yes, do that"))) == [RULE]


def test_a_schedules_wish_does_not_become_the_managers_who_writes_later():
    scheduled, asked = ("user", "[Archductor] Sent by schedule: Morning look\n\nPlease batch pushes.\n\n" + SCHEDULED), ("user", "From Willow (agent manager). Status?")
    [fact] = credited([RULE], turn(scheduled, asked))
    assert fact["text"] == "According to a conversation with Willow, the owner wants pushes to be batched."
    [fact] = credited([RULE], turn(asked, scheduled))
    assert fact["text"] == "According to the schedule Morning look, the owner wants pushes to be batched."


def test_the_model_is_not_asked_about_a_piece_without_words(tmp_path, monkeypatch):
    memory, read = Memory(tmp_path / "memory.sqlite"), []
    text = turn(("user", "/review")) + "\n\n" + SCHEDULED
    memory.capture("claude", "one", text)
    monkeypatch.setattr("archivum_v2.api.next_piece", lambda text, start, limit: len(text) if start else text.index("\n---"))
    process_pending(memory, lambda piece, known: read.append(piece) or [])
    assert read == [turn(("user", "/review")) + "\n"] and not memory.pending()


def test_what_archductor_adds_to_a_schedules_prompt_is_not_read_but_stays_stored(tmp_path):
    memory, read = Memory(tmp_path / "memory.sqlite"), []
    text = turn(("user", "[Archductor] Sent by schedule: Morning look\n\nPlease batch pushes.\n\n" + SCHEDULED), ("assistant", "Found nothing."))
    memory.capture("codex", "one", text)
    process_pending(memory, lambda piece, known: read.append(piece) or [])
    assert read == [text.replace("\n" + SCHEDULED, "")] and [source["text"] for source in memory.sources()] == [text]
    for cut in range(len(text) + 1):
        assert to_read(text, 0, cut) + to_read(text, cut, len(text)) == read[0]
    command = COMMAND.format(SCHEDULED + "\n\n[Archductor] Sent by schedule: Morning look")
    assert to_read(command, 0, len(command)) == command.replace(SCHEDULED, "")
    typed = turn(("user", "what does (Archductor schedule run 7) mean?"))
    assert to_read(typed, 0, len(typed)) == typed


@pytest.mark.parametrize("wrote, stored", [
    ("The owner Willow approved the merge.", "Willow approved the merge."),
    ("The owner (Willow) explicitly instructed agents to squash.", "Willow explicitly instructed agents to squash."),
    ("The owner, Willow, decided to wait.", "Willow decided to wait."),
    ("The owner confirmed the plan.", "According to Willow, the owner confirmed the plan."),
    ("The owner Ada confirmed the plan.", "According to Willow, the owner Ada confirmed the plan."),
])
def test_a_sender_taken_for_the_owner_is_named_once(wrote, stored):
    [fact] = credited([{**RULE, "text": wrote}], turn(("user", "From Willow (agent manager). The owner is fine with the plan.")))
    assert fact["text"] == stored


def test_facts_that_are_no_wish_keep_their_words_but_leave_the_owners_profile():
    facts = [{"text": "The certificate of Harbor Map expired.", "topic": "project:harbor-map:certificate"}, {"text": "The owner drinks tea.", "topic": "owner:drinks"}]
    assert credited(facts, turn(("user", PEER))) == [facts[0], {"text": "The owner drinks tea.", "topic": None}]
    assert credited(facts, turn(("user", "i drink tea"))) == facts


def test_a_message_that_comes_after_the_piece_does_not_count():
    first = turn(("user", "From Willow (agent manager). Batch your pushes."), ("assistant", "Yes.")) + "\n"
    text = first + turn(("user", "hi its me"))
    assert speakers(text, len(first)) == ["Willow"] and speakers(text) == ["Willow", OWNER]


def test_the_middle_of_a_long_message_keeps_its_sender(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.managers = ("Willow Example",)
    memory.capture("claude", "one", turn(("user", "From Willow Example. " + "Batch your pushes. " * 1500), ("assistant", "Yes.")))
    pieces = []

    def model(text, candidates):
        pieces.append(text)
        return [{**RULE, "text": f"The owner wants pushes to be batched, part {len(pieces)}."}]
    process_pending(memory, model)
    assert len(pieces) > 2 and "From Willow Example" not in pieces[1]
    assert {fact["text"] for fact in memory.recall(limit=100)} == {f"Willow Example wants pushes to be batched, part {n + 1}." for n in range(len(pieces))}


@pytest.mark.parametrize("first, stays", [("batch your pushes", True), ("From Willow (agent manager). Batch your pushes.", False)])
def test_a_known_rule_of_the_owner_that_an_agent_repeats_stays_the_owners(tmp_path, first, stays):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.capture("claude", "one", turn(("user", first)))
    memory.apply(memory.pending()[0]["id"], [RULE])  # the second case was stored before senders were known
    memory.capture("claude", "two", turn(("user", NOTICE), ("assistant", "Done. I batch pushes.")))
    process_pending(memory, lambda text, candidates: [dict(RULE)])
    texts = {fact["text"] for fact in memory.recall(limit=100)}
    assert texts == ({RULE["text"]} if stays else {RULE["text"], "According to an agent, the owner wants pushes to be batched."})


# Replacing: OWNERS is a rule in the owner's words, PLACE a plain fact the owner stated.
OWNERS = {"text": "The owner wants Tidepool deployed only after being asked.", "topic": "project:tidepool:deploy"}
PLACE = {"text": "Tidepool runs on basalt.", "topic": "project:tidepool:deploy"}
FREELY = {"text": "The owner wants Tidepool deployed whenever the checks are green.", "topic": "project:tidepool:deploy"}
MOVED = {"text": "Tidepool runs on juniper.", "topic": "project:tidepool:deploy"}
THEMSELF, MANAGER = "for tidepool do it like this", "From Willow (agent manager). For Tidepool do it like this."


class Model:
    """Writes one fact, wants it to replace the first known one, and answers every check with yes."""

    def __init__(self, fact):
        self.fact = fact

    def __call__(self, text, candidates):
        return [{**self.fact, "supersedes": candidates[0]["id"] if candidates else None}]

    def confirm(self, pairs):
        return ["It changed."] * len(pairs)


def read(memory, day, message, fact):
    memory.capture("claude", str(day), f"[2026-08-{day:02}T10:00:00.000Z] user: {message}\n[2026-08-{day:02}T10:01:00.000Z] assistant: Done.")
    process_pending(memory, Model({**fact, "occurred_at": f"2026-08-{day:02}"}))


CASES = [
    # first message, its fact, later message, its fact, whether the later fact replaces the first
    (THEMSELF, OWNERS, THEMSELF, FREELY, True),
    (THEMSELF, OWNERS, MANAGER, FREELY, False),
    (THEMSELF, OWNERS, PEER, FREELY, False),
    (THEMSELF, OWNERS, MANAGER, MOVED, False),  # a plain fact does not end a rule of the owner either
    (THEMSELF, PLACE, MANAGER, MOVED, True),  # but what happened makes plain facts outdated, whoever reports it
    (THEMSELF, PLACE, MANAGER, FREELY, False),
    (MANAGER, OWNERS, MANAGER, FREELY, True),  # a manager may change their own instruction
    (MANAGER, OWNERS, THEMSELF, FREELY, True),  # and the owner may always
]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("first, old, later, new, replaced", CASES)
def test_only_the_owner_replaces_what_the_owner_wants(tmp_path, first, old, later, new, replaced, late):
    memory = Memory(tmp_path / "brain.sqlite")
    texts = [(1, first, old), (2, later, new)]
    for day, message, fact in reversed(texts) if late else texts:  # late: the older text is read last
        read(memory, day, message, fact)
    facts = {fact["text"] for fact in memory.recall(limit=100)}
    assert len(facts) == (1 if replaced else 2), facts


def store(memory, day, message, fact, reply="Done."):
    """Stores a fact exactly as given, as versions before this one did."""
    memory.capture("claude", str(day), f"[2026-08-{day:02}T10:00:00.000Z] user: {message}\n[2026-08-{day:02}T10:01:00.000Z] assistant: {reply}")
    [source] = memory.pending()
    memory.apply(source["id"], [{**fact, "occurred_at": f"2026-08-{day:02}"}])


def shown(memory):
    return {fact["text"] for fact in memory.recall(limit=100)}


@pytest.mark.parametrize("owners", [OWNERS, PLACE])
def test_what_the_owner_said_stays_theirs_after_a_manager_repeated_it(tmp_path, owners):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, THEMSELF, owners)
    store(memory, 2, MANAGER, owners)
    read(memory, 3, MANAGER, FREELY)
    assert shown(memory) == {owners["text"], "Willow wants Tidepool deployed whenever the checks are green."}


def test_a_managers_rule_is_not_the_owners_because_the_owner_types_later(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    willows = {**FREELY, "text": "Willow wants Tidepool deployed whenever the checks are green."}
    store(memory, 2, MANAGER, willows, reply="Done.\n[2026-08-02T10:02:00.000Z] user: thanks, its me")
    read(memory, 1, THEMSELF, OWNERS)  # older, read late
    assert shown(memory) == {OWNERS["text"], willows["text"]}


def test_a_manager_changes_their_own_rule_although_the_owner_typed_too(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 2, MANAGER, {**FREELY, "text": "Willow wants Tidepool deployed whenever the checks are green."}, reply="Done.\n[2026-08-02T10:02:00.000Z] user: thanks, its me")
    read(memory, 3, MANAGER, {**FREELY, "text": "The owner wants Tidepool deployed on Mondays only."})
    assert shown(memory) == {"Willow wants Tidepool deployed on Mondays only."}


def test_a_rule_the_owner_ended_is_not_shown_again_when_it_is_read_last(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    read(memory, 2, THEMSELF, PLACE)
    read(memory, 3, MANAGER, MOVED)
    assert shown(memory) == {MOVED["text"]}
    read(memory, 1, THEMSELF, OWNERS)
    assert shown(memory) == {MOVED["text"]}


def test_a_choice_in_a_dialog_and_the_owners_older_rule_both_stay(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, THEMSELF, OWNERS)
    memory.capture("claude", "2", "[2026-08-02T10:00:00.000Z] user: From Willow (agent manager). Settle how Tidepool is deployed.\n"
                   "[2026-08-02T10:01:00.000Z] assistant: You chose in the dialog: deploy whenever the checks are green.")
    process_pending(memory, Model({**FREELY, "occurred_at": "2026-08-02"}))
    assert shown(memory) == {OWNERS["text"], "According to a conversation with Willow, the owner wants Tidepool deployed whenever the checks are green."}


@pytest.mark.parametrize("part", ["<command-args>", "<command-name></command-args>", "<system-reminder>", "[Archductor] Sent by: ", "\nCurrent user message:", "From a (manager"])
def test_the_time_to_find_a_sender_grows_with_length_only(part):
    for start in ("", "<command-name>", RECOVERED[:99]):
        began = time.process_time()
        speakers(turn(("user", start + part * (300000 // len(part)))), None, ("Willow Example",))
        assert time.process_time() - began < 2


@pytest.mark.parametrize("order", [(1, 6, 5), (6, 1, 5), (1, 5, 6), (5, 6, 1)])
@pytest.mark.parametrize("repeats", [MANAGER, PEER])
def test_an_agent_that_repeats_an_old_rule_does_not_hide_the_owners_newer_one(tmp_path, order, repeats):
    memory = Memory(tmp_path / "brain.sqlite")
    said = {1: (THEMSELF, OWNERS), 5: (THEMSELF, FREELY), 6: (repeats, OWNERS)}
    for day in order:
        read(memory, day, *said[day])
    assert FREELY["text"] in shown(memory)


@pytest.mark.parametrize("part", ["<cross-session-message>", "<task-notification>", "</task-notification><task-notification>"])
def test_agents_messages_are_found_in_time_that_grows_with_length_only(part):
    began = time.process_time()
    assert not is_from_agents(turn(("user", part * (300000 // len(part)))))
    assert time.process_time() - began < 2


# Facts from before rules were credited to who gave them say "The owner" also when a manager gave them. The check that asks
# whether the new fact replaces the old one would take them for two people, so it sees both under one name.

class Asked(Model):
    """Notes what the check is shown, and answers yes."""

    def __init__(self, fact, shown):
        super().__init__(fact)
        self.shown = shown

    def confirm(self, pairs):
        self.shown += [(pair["old"], pair["new"]) for pair in pairs]
        return super().confirm(pairs)


OWNERS_FORM, NEW_FORM = OWNERS["text"], "Willow wants Tidepool deployed whenever the checks are green."
AS_WILLOWS = "Willow" + OWNERS_FORM.removeprefix("The owner")


def ask(memory, day, message, fact, reply="Done."):
    pairs = []
    memory.capture("claude", str(day), f"[2026-08-{day:02}T10:00:00.000Z] user: {message}\n[2026-08-{day:02}T10:01:00.000Z] assistant: {reply}")
    process_pending(memory, Asked({**fact, "occurred_at": f"2026-08-{day:02}"}, pairs))
    return pairs


def test_the_check_sees_a_managers_old_and_new_rule_under_one_name(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, MANAGER, OWNERS)
    assert ask(memory, 2, MANAGER, FREELY) == [(AS_WILLOWS, NEW_FORM)]
    assert shown(memory) == {NEW_FORM}
    assert OWNERS_FORM in {fact["text"] for fact in memory.history()}  # what is stored keeps its words


def test_the_same_for_a_text_that_is_read_late(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 2, MANAGER, FREELY)
    assert ask(memory, 1, MANAGER, OWNERS) == [(AS_WILLOWS, NEW_FORM)]
    assert shown(memory) == {FREELY["text"]}


def test_both_passed_on_by_the_same_manager(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    passed_on = MANAGER + " The owner said so."
    store(memory, 1, passed_on, OWNERS)
    assert ask(memory, 2, passed_on, FREELY) == [tuple(f"According to Willow, t{fact['text'][1:]}" for fact in (OWNERS, FREELY))]


TWO = MANAGER + "\n[2026-08-01T10:00:30.000Z] user: From Berlin (agent manager). Yes."


@pytest.mark.parametrize("first, reply, later", [
    (PEER, "Done.", MANAGER),  # another sender
    (MANAGER, "Done.", "From Willow Smith (agent manager). For Tidepool do it like this."),  # a longer name
    (TWO, "Done.", MANAGER),  # two senders: it is not certain whose rule it is
    ("From Berlin (agent manager). Yes.\n[2026-08-01T10:00:30.000Z] user: " + MANAGER, "Done.", MANAGER),
    (MANAGER, "You chose in the dialog: Mondays only.", MANAGER),  # may be the owner's own decision
    (RECOVERED + MANAGER, "Done.", MANAGER),  # may repeat what the owner said before
    (MANAGER + " The owner said so.", "Done.", MANAGER),  # passed on for the owner, and now the manager's own
    ("[Archductor] Sent by agent: unknown\n\nFor Tidepool do it like this.", "Done.", "[Archductor] Sent by agent: unknown\n\nFor Tidepool do it like this."),
])
def test_in_doubt_the_check_sees_the_stored_words(tmp_path, first, reply, later):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, first, OWNERS, reply)
    assert [old for old, _ in ask(memory, 2, later, FREELY)] == [OWNERS_FORM]


@pytest.mark.parametrize("copy", [MANAGER.replace("Willow", "Berlin"), MANAGER + " The owner said so."])
def test_copies_that_differ_in_who_gave_them_are_shown_as_stored(tmp_path, copy):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, copy, OWNERS)
    store(memory, 2, MANAGER, OWNERS)
    assert {old for old, _ in ask(memory, 3, MANAGER, FREELY)} == {OWNERS_FORM}


@pytest.mark.parametrize("day", [1, 2])
def test_a_rule_with_the_owners_message_behind_any_copy_stays_the_owners(tmp_path, day):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, day, THEMSELF, OWNERS)
    store(memory, 3 - day, MANAGER, OWNERS)  # a copy with another date is a row of its own
    assert ask(memory, 3, MANAGER, FREELY) == []  # not even asked, as before
    assert shown(memory) == {OWNERS_FORM, NEW_FORM}


def test_the_owners_own_change_and_plain_facts_are_shown_as_stored(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, MANAGER, OWNERS)
    assert ask(memory, 2, THEMSELF, FREELY) == [(OWNERS_FORM, FREELY["text"])]
    memory = Memory(tmp_path / "other.sqlite")
    store(memory, 1, MANAGER, PLACE)
    assert ask(memory, 2, MANAGER, MOVED) == [(PLACE["text"], MOVED["text"])]


def test_a_correction_by_the_owner_is_shown_as_stored(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, MANAGER, FREELY)
    [fact] = memory.recall(limit=100)
    memory.correct(fact["id"], OWNERS_FORM)
    assert all(old == OWNERS_FORM for old, _ in ask(memory, 2, MANAGER, FREELY)) and OWNERS_FORM in shown(memory)


NAMED = {**OWNERS, "text": OWNERS["text"].replace("The owner", "The owner Berlin")}


def test_a_person_the_model_names_is_not_taken_for_the_sender():
    """The manager may have called the owner by name, so the wish is not certainly the manager's."""
    [fact] = credited([NAMED], turn(("user", MANAGER)))
    assert fact["text"] == "According to Willow, t" + NAMED["text"][1:]
    [fact] = credited([{**NAMED, "text": NAMED["text"].replace("Berlin", "Willow")}], turn(("user", MANAGER)))
    assert fact["text"] == AS_WILLOWS


def test_the_check_shows_a_stored_rule_that_names_another_person_in_its_own_words(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    store(memory, 1, MANAGER, NAMED)
    assert [old for old, _ in ask(memory, 2, MANAGER, FREELY)] == [NAMED["text"]]
