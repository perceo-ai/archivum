import pytest

from archivum_v2.api import process_pending
from archivum_v2.memory import Memory
from archivum_v2.speakers import OWNER, credited, is_will, speaker, speakers

AT = "[2026-08-01T10:00:00.000Z]"
PEER = ('Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/example.sock" from-name="tidepool-review-12">\nPlease always squash.\n'
        "</cross-session-message>\n\nThis came from another Claude session — not typed by your user, but very likely working on their behalf.")
NOTICE = "[SYSTEM NOTIFICATION - NOT USER INPUT]\n<task-notification>\n<status>completed</status>\n</task-notification>"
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
    ("/review now\n\n[Archductor] Sent by manager: Willow (chat #12)", "Willow"),
    ("<system-reminder>Be brief.</system-reminder>", "an automatic message"),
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
    assert len(pieces) > 2 and not pieces[1].startswith("[")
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
