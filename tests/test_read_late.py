"""An older text that is read after a newer one: its outdated facts are stored as already replaced."""
import httpx
import pytest

from archivum_v2.api import CHECKS_PER_PIECE, CHECKS_PER_REQUEST, process_pending
from archivum_v2.memory import Memory

TOPIC = "project:tide:host"
OLD = {"text": "The tide app runs on basalt", "topic": TOPIC, "occurred_at": "2026-03-04"}
NEW = {"text": "The tide app runs on juniper", "topic": TOPIC, "occurred_at": "2026-03-04"}
MORNING, NOON, EVENING = (f"2026-03-04T{hour}:00:00.000Z" for hour in ("09", "12", "18"))


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "brain.sqlite")


class Model:
    """Finds the given facts in a text, proposes nothing by itself, and answers the check with `approve`."""

    def __init__(self, *facts, approve=True):
        self.facts, self.approve, self.asked = facts, approve, []

    def __call__(self, text, candidates):
        known = {fact["text"]: fact["id"] for fact in candidates}
        return [{**fact, "supersedes": known.get(fact.get("supersedes"))} for fact in self.facts]

    def confirm(self, pairs):
        self.asked.append([(pair["old"], pair["new"]) for pair in pairs])
        if isinstance(self.approve, Exception):
            raise self.approve
        return ["It moved." if self.approve is True or (pair["old"], pair["new"]) in (self.approve or ()) else "" for pair in pairs]


def read(memory, name, at, *facts, approve=True, text=None):
    said = ". ".join([name, *(fact["text"] for fact in facts)])  # a text says its facts, unless the test gives another one
    source = memory.capture("claude", name, text or (f"[{at}] user: {said}" if at else f"user: {said}"))
    model = Model(*facts, approve=approve)
    process_pending(memory, model)
    assert memory.source_status(source) == "done"
    return source, model


def current(memory):
    return {fact["text"] for fact in memory.recall(limit=100)}


def fact_id(memory, fact):
    return next(row["id"] for row in memory.history() if row["text"] == fact["text"])


def link(memory):
    with memory.connect() as database:
        return [tuple(row) for row in database.execute(
            "SELECT n.text, o.text, r.reason FROM replacements r JOIN facts n ON n.id = r.fact_id JOIN facts o ON o.id = r.old_id AND n.supersedes = o.id")]


def test_an_older_fact_read_late_is_stored_as_already_replaced(memory):
    read(memory, "evening", EVENING, NEW)
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == [[(OLD["text"], NEW["text"])]]  # the older fact is the old one, although it was read last
    assert current(memory) == {NEW["text"]}
    assert link(memory) == [(NEW["text"], OLD["text"], "It moved.")]


@pytest.mark.parametrize("approve", [False, httpx.ReadTimeout("slow"), ValueError("unreadable answer")])
def test_without_a_clear_yes_both_stay(memory, approve):
    read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, OLD, approve=approve)
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == []


def test_an_extractor_that_cannot_be_asked_keeps_both(memory):
    read(memory, "evening", EVENING, NEW)
    memory.capture("claude", "morning", f"[{MORNING}] user: morning")
    process_pending(memory, lambda text, candidates: [dict(OLD)])
    assert current(memory) == {OLD["text"], NEW["text"]}


@pytest.mark.parametrize("newer_at, older_at", [(EVENING, EVENING), (None, MORNING), (EVENING, None), (MORNING, EVENING)])
def test_nothing_is_asked_unless_the_other_fact_is_certainly_later(memory, newer_at, older_at):
    read(memory, "first", newer_at, NEW)
    _, model = read(memory, "second", older_at, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_a_session_that_goes_on_after_the_newer_fact_is_not_older(memory):
    read(memory, "noon", NOON, NEW)
    _, model = read(memory, "long", None, OLD, text=f"[{MORNING}] user: begin\n[{EVENING}] user: end")
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


@pytest.mark.parametrize("old", [
    {**OLD, "topic": "project:garden:host"}, {**OLD, "topic": None}, {**OLD, "occurred_at": "2026-03-05"}, {**OLD, "kind": "problem"},
])
def test_only_an_ordinary_fact_of_the_same_topic_that_is_not_about_a_later_day_is_asked_about(memory, old):
    read(memory, "evening", EVENING, NEW)
    _, model = read(memory, "morning", MORNING, old)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


DAWN = "2026-03-04T06:00:00.000Z"
FIRST = {**OLD, "text": "The tide app runs on slate"}


@pytest.mark.parametrize("topic", ["project:tide:server", "machine:basalt:apps", None])
def test_a_newer_fact_that_the_model_wanted_to_replace_is_asked_about_under_any_topic(memory, topic):
    read(memory, "evening", EVENING, NEW)
    old = {**OLD, "topic": topic, "supersedes": NEW["text"]}  # the model does not know that this text is the older one
    _, model = read(memory, "morning", MORNING, old)
    assert model.asked == [[(OLD["text"], NEW["text"])]]
    assert current(memory) == {NEW["text"]} and link(memory) == [(NEW["text"], OLD["text"], "It moved.")]


@pytest.mark.parametrize("approve", [False, httpx.ReadTimeout("slow")])
def test_a_wanted_replacement_turned_around_also_needs_a_clear_yes(memory, approve):
    read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, {**OLD, "topic": "project:tide:server", "supersedes": NEW["text"]}, approve=approve)
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == []


def test_a_wanted_replacement_is_not_turned_around_when_the_order_is_unclear(memory):
    read(memory, "first", EVENING, NEW)
    _, model = read(memory, "second", None, {**OLD, "topic": "project:tide:server", "supersedes": NEW["text"]})
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_the_fact_the_model_named_is_asked_about_before_others_of_the_same_topic(memory):
    read(memory, "noon", NOON, NEW)
    for hour in range(3):
        at = f"2026-03-04T{18 + hour}:00:00.000Z"
        read(memory, f"evening {hour}", at, {**NEW, "text": f"The tide app has {hour + 5} hosts"}, text=f"[{at}] user: tide has {hour + 5} hosts")
    _, model = read(memory, "morning", MORNING, {**OLD, "supersedes": NEW["text"]}, approve={(OLD["text"], NEW["text"])})
    assert model.asked[0][0] == (OLD["text"], NEW["text"]) and sum(map(len, model.asked)) == 3
    assert OLD["text"] not in current(memory)


def three_versions(memory, middle=OLD, middle_at=MORNING, **options):
    """Slate at dawn, juniper in the evening, and basalt from between them, read last."""
    dawn, _ = read(memory, "dawn", DAWN, FIRST)
    evening, _ = read(memory, "evening", EVENING, {**NEW, "supersedes": FIRST["text"]})
    late, model = read(memory, "morning", middle_at, middle, **options)
    return dawn, evening, late, model


def test_a_late_fact_takes_its_place_between_two_versions(memory):
    *_, model = three_versions(memory)
    assert model.asked == [[(OLD["text"], NEW["text"])]]
    assert current(memory) == {NEW["text"]}
    assert sorted(link(memory)) == [(OLD["text"], FIRST["text"], "It moved."), (NEW["text"], OLD["text"], "It moved.")]


def test_without_a_clear_yes_the_versions_stay_linked_as_they_were(memory):
    three_versions(memory, approve=False)
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == [(NEW["text"], FIRST["text"], "It moved.")]


NIGHT = "2026-03-04T05:00:00.000Z"


def test_a_fact_from_before_both_versions_is_replaced_by_the_older_of_them(memory):
    *_, model = three_versions(memory, middle_at=NIGHT)
    assert model.asked == [[(OLD["text"], FIRST["text"])]]  # asked about the fact that takes its place, not about the newest
    assert current(memory) == {NEW["text"]}
    assert sorted(link(memory)) == [(NEW["text"], FIRST["text"], "It moved."), (FIRST["text"], OLD["text"], "It moved.")]


@pytest.mark.parametrize("approve", [False, httpx.ReadTimeout("slow")])
def test_a_fact_from_before_both_versions_also_needs_a_clear_yes(memory, approve):
    three_versions(memory, middle_at=NIGHT, approve=approve)
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == [(NEW["text"], FIRST["text"], "It moved.")]


@pytest.mark.parametrize("dawn", [None, NIGHT])
def test_a_fact_is_not_placed_below_a_replaced_one_that_is_not_certainly_later(memory, dawn):
    read(memory, "dawn", dawn, FIRST)
    read(memory, "evening", EVENING, {**NEW, "occurred_at": "2026-03-05", "supersedes": FIRST["text"]})
    assert current(memory) == {NEW["text"]}
    _, model = read(memory, "night", NIGHT, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


@pytest.mark.parametrize("first", [{**FIRST, "occurred_at": "2026-03-03"}, {**FIRST, "occurred_at": None}])
def test_a_replaced_fact_about_an_earlier_day_or_the_past_does_not_replace_a_late_one(memory, first):
    read(memory, "dawn", DAWN, first)
    read(memory, "evening", EVENING, {**NEW, "supersedes": first["text"]})
    assert current(memory) == {NEW["text"]}
    _, model = read(memory, "night", NIGHT, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


@pytest.mark.parametrize("repeated", [False, True])
def test_a_fact_that_the_owner_rejected_does_not_replace_a_late_one(memory, repeated):
    read(memory, "dawn", DAWN, FIRST)
    corrected = {**NEW, "text": "The tests of the tide app run on slate"}
    memory.correct(fact_id(memory, FIRST), corrected["text"])
    if repeated:  # the newest copy of the correction is then no longer the owner's
        read(memory, "next year", "2027-03-04T09:00:00.000Z", {**corrected, "occurred_at": "2027-03-04"})
        assert [row["text"] for row in memory.history()].count(corrected["text"]) == 2
    _, model = read(memory, "night", NIGHT, OLD)
    assert (OLD["text"], FIRST["text"]) not in sum(model.asked, []) and current(memory) == {corrected["text"], OLD["text"]}


def test_in_a_longer_history_late_facts_take_their_places_in_any_order(memory):
    hosts = [{**OLD, "text": f"The tide app runs on {name}"} for name in ("slate", "flint", "marlin", "basalt", "juniper")]
    ats = [f"2026-03-04T{hour:02}:00:00.000Z" for hour in (5, 8, 11, 14, 17)]
    read(memory, "3", ats[3], hosts[3])
    read(memory, "4", ats[4], {**hosts[4], "supersedes": hosts[3]["text"]})
    for number in (1, 0, 2):
        read(memory, str(number), ats[number], hosts[number])
    assert current(memory) == {hosts[4]["text"]}
    assert {pair[:2] for pair in link(memory)} == {(new["text"], old["text"]) for old, new in zip(hosts, hosts[1:])}


def test_what_a_fact_below_the_newest_hides_does_not_depend_on_the_newest(memory):
    for number, (left, links) in enumerate([
            ({NEW["text"]}, [(NEW["text"], OLD["text"])]),       # dawn: the newest now follows the oldest
            ({FIRST["text"]}, [(FIRST["text"], OLD["text"])]),   # evening
            ({NEW["text"]}, [(NEW["text"], FIRST["text"])])]):   # night
        copy = Memory(memory.path.with_name(f"copy{number}.sqlite"))
        sources = three_versions(copy, middle_at=NIGHT)[:3]
        copy.delete_source(sources[number])
        assert current(copy) == left and [pair[:2] for pair in link(copy)] == links
    three_versions(memory, middle_at=NIGHT)
    memory.undo_replacement(fact_id(memory, FIRST))
    assert current(memory) == {NEW["text"], OLD["text"]} and link(memory) == [(NEW["text"], FIRST["text"], "It moved.")]


def test_a_late_fact_that_replaces_another_one_is_not_put_between(memory):
    other = {**OLD, "text": "The tide app is hosted on flint", "topic": "project:tide:server"}
    read(memory, "night", "2026-03-04T05:00:00.000Z", other)
    three_versions(memory, {**OLD, "supersedes": other["text"]})
    assert current(memory) == {OLD["text"], NEW["text"]}
    assert sorted(link(memory)) == [(OLD["text"], other["text"], "It moved."), (NEW["text"], FIRST["text"], "It moved.")]


def test_undoing_the_newest_step_brings_back_the_fact_in_between(memory):
    three_versions(memory)
    memory.undo_replacement(fact_id(memory, NEW))
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == [(OLD["text"], FIRST["text"], "It moved.")]


def test_deleting_any_of_three_sessions_hides_nothing_that_is_still_true(memory):
    for number, (left, links) in enumerate([
            ({NEW["text"]}, [(NEW["text"], OLD["text"])]),       # dawn
            ({FIRST["text"], OLD["text"]}, []),                  # evening: nothing says any more that they are out of date
            ({NEW["text"]}, None)]):                             # morning
        copy = Memory(memory.path.with_name(f"copy{number}.sqlite"))
        sources = three_versions(copy)[:3]
        copy.delete_source(sources[number])
        assert current(copy) == left
        assert links is None or [pair[:2] for pair in link(copy)] == links


def test_a_fact_the_owner_restored_stays_when_an_older_session_repeats_it_under_another_topic(memory):
    read(memory, "dawn", DAWN, OLD)
    read(memory, "evening", EVENING, {**NEW, "supersedes": OLD["text"]})
    memory.undo_replacement(fact_id(memory, NEW))
    _, model = read(memory, "morning", MORNING, {**OLD, "topic": "project:tide:server", "supersedes": NEW["text"]})
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_when_the_later_statements_are_deleted_the_fact_said_last_is_current(memory):
    """The newer fact was said three times. What is left of it is older than the fact it replaced."""
    noon, _ = read(memory, "noon", NOON, NEW)
    evening, _ = read(memory, "evening", "2026-03-05T21:00:00.000Z", {**NEW, "occurred_at": "2026-03-05"})
    read(memory, "night", "2026-03-04T02:00:00.000Z", NEW)
    read(memory, "morning", MORNING, OLD)
    assert current(memory) == {NEW["text"]}
    memory.delete_source(noon)
    assert current(memory) == {NEW["text"]}  # the evening is still later than the morning
    memory.delete_source(evening)
    assert OLD["text"] in current(memory) and link(memory) == []


def test_a_fact_that_is_now_only_stated_earlier_no_longer_hides_a_later_one_under_a_third(memory):
    third = {**NEW, "text": "The tide app runs on flint", "occurred_at": "2026-03-05", "supersedes": NEW["text"]}
    read(memory, "noon", NOON, OLD)
    evening, _ = read(memory, "evening", EVENING, {**NEW, "supersedes": OLD["text"]})
    read(memory, "morning", MORNING, NEW)
    newest, _ = read(memory, "newest", "2026-03-05T09:00:00.000Z", third)
    assert current(memory) == {third["text"]}
    memory.delete_source(evening)
    memory.delete_source(newest)
    assert OLD["text"] in current(memory)  # said at noon, and what is left of the other is from the morning


def test_after_a_deletion_older_copies_of_the_statement_are_checked_too(memory):
    first = {**NEW, "occurred_at": "2026-03-04"}
    read(memory, "day 1", "2026-03-04T03:00:00.000Z", first)
    again, _ = read(memory, "day 2", "2026-03-05T04:00:00.000Z", {**first, "occurred_at": "2026-03-05"})
    read(memory, "late", "2026-03-05T01:00:00.000Z", {**OLD, "occurred_at": "2026-03-05"})
    third = {**NEW, "text": "The tide app runs on flint", "occurred_at": "2026-03-05", "supersedes": NEW["text"]}
    newest, _ = read(memory, "newest", "2026-03-05T18:00:00.000Z", third)
    memory.delete_source(again)
    memory.delete_source(newest)
    assert OLD["text"] in current(memory)


def test_a_restored_fact_stays_current_when_its_session_is_deleted_and_another_copy_is_hidden(memory):
    dawn, _ = read(memory, "dawn", DAWN, {**OLD, "occurred_at": "2026-03-03"})
    read(memory, "evening", EVENING, {**NEW, "supersedes": OLD["text"]})
    memory.undo_replacement(fact_id(memory, NEW))
    with memory.connect() as database:  # another copy of the restored statement, which is still replaced
        database.execute("INSERT INTO sources(id, agent, external_id, text, digest, recorded_at, status) SELECT 'copy', agent, 'copy', text, 'copy', recorded_at, 'done' FROM sources WHERE id = ?", (dawn,))
        database.execute("INSERT INTO facts(id, text, occurred_at, recorded_at, source_id, topic) SELECT 'copy', text, occurred_at, recorded_at, 'copy', topic FROM facts WHERE text = ?", (OLD["text"],))
        database.execute("INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES ('private:owner', 'copy', 'copy')")
        database.execute("UPDATE facts SET supersedes = 'copy' WHERE text = ?", (NEW["text"],))
    assert current(memory) == {OLD["text"], NEW["text"]}
    memory.delete_source(dawn)
    assert current(memory) == {OLD["text"], NEW["text"]}


def test_a_restored_fact_that_the_owner_corrected_does_not_come_back_when_its_session_is_deleted(memory):
    dawn, _ = read(memory, "dawn", DAWN, OLD)
    read(memory, "evening", EVENING, {**NEW, "supersedes": OLD["text"]})
    restored = memory.undo_replacement(fact_id(memory, NEW))
    memory.correct(restored, "The tide app runs on marlin")
    memory.delete_source(dawn)
    assert OLD["text"] not in current(memory) and "The tide app runs on marlin" in current(memory)


def test_a_newer_copy_keeps_the_reason_when_the_older_copy_is_deleted(memory):
    read(memory, "morning", MORNING, OLD)
    noon, _ = read(memory, "noon", NOON, {**NEW, "supersedes": OLD["text"]})
    evening, _ = read(memory, "evening", "2026-03-05T21:00:00.000Z", {**NEW, "occurred_at": "2026-03-05"})
    with memory.connect() as database:  # the evening confirmed it, so deleting noon takes nothing back
        database.execute("UPDATE replacement_sources SET source_id = ?", (evening,))
    memory.delete_source(noon)
    assert current(memory) == {NEW["text"]} and link(memory) == [(NEW["text"], OLD["text"], "It moved.")]
    memory.delete_source(evening)
    assert current(memory) == {OLD["text"]}


def test_the_reason_is_handed_down_when_the_fact_in_between_is_deleted(memory):
    late = three_versions(memory)[2]
    memory.delete_source(late)
    assert current(memory) == {NEW["text"]} and link(memory) == [(NEW["text"], FIRST["text"], "It moved.")]


def test_a_fact_the_owner_restored_is_not_replaced_again(memory):
    read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, OLD)
    assert memory.undo_replacement(fact_id(memory, NEW)) == fact_id(memory, OLD)
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == []
    _, model = read(memory, "another morning", "2026-03-04T08:00:00.000Z", {**OLD, "text": OLD["text"].upper()})
    assert model.asked == [] and {text.lower() for text in current(memory)} == {OLD["text"].lower(), NEW["text"].lower()}


def test_a_restored_fact_that_the_owner_then_corrected_stays_as_corrected(memory):
    read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, OLD)
    memory.undo_replacement(fact_id(memory, NEW))
    memory.correct(fact_id(memory, OLD), "The tide app also runs on basalt")
    _, model = read(memory, "another morning", "2026-03-04T08:00:00.000Z", OLD)
    assert model.asked == [] and current(memory) == {NEW["text"], "The tide app also runs on basalt"}


def test_a_newer_fact_that_was_itself_replaced_is_used(memory):
    read(memory, "noon", NOON, {**NEW, "text": "The tide app runs on slate"})
    read(memory, "evening", EVENING, {**NEW, "supersedes": "The tide app runs on slate"})
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == [[(OLD["text"], "The tide app runs on slate")]] and current(memory) == {NEW["text"]}


def test_a_newer_session_that_began_before_the_older_text_is_not_certainly_later(memory):
    read(memory, "long", None, NEW, text=f"[{MORNING}] user: begin\n[{EVENING}] user: end")
    _, model = read(memory, "noon", NOON, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_a_text_that_fails_halfway_keeps_what_was_linked(memory, monkeypatch):
    monkeypatch.setattr("archivum_v2.api.PIECE_CHARS", 60)
    read(memory, "evening", EVENING, NEW)
    source = memory.capture("claude", "morning", f"[{MORNING}] user: moved it" + "\n" + "x" * 100)
    model = Model(OLD)

    def fails_after_the_first(text, candidates):
        if not text.startswith("["):
            raise ValueError("unreadable answer")
        return model(text, candidates)

    fails_after_the_first.confirm = model.confirm
    process_pending(memory, fails_after_the_first)
    assert memory.source_status(source) == "failed" and current(memory) == {NEW["text"]}
    process_pending(memory, model)  # the rest repeats the fact: known to be old, so nothing is asked again
    assert memory.source_status(source) == "done" and len(model.asked) == 1
    assert current(memory) == {NEW["text"]} and len(link(memory)) == 1


def test_deleting_the_newer_session_makes_the_older_fact_current(memory):
    evening, _ = read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, OLD)
    memory.delete_source(evening)
    assert current(memory) == {OLD["text"]} and link(memory) == []


def test_deleting_the_older_session_leaves_the_newer_fact(memory):
    read(memory, "evening", EVENING, NEW)
    morning, _ = read(memory, "morning", MORNING, OLD)
    memory.delete_source(morning)
    assert current(memory) == {NEW["text"]} and link(memory) == [] and len(memory.history()) == 1
    assert memory.history()[0]["supersedes"] is None


def test_deleting_the_only_later_statement_takes_the_replacement_back(memory):
    read(memory, "dawn", "2026-03-04T06:00:00.000Z", NEW)
    evening, _ = read(memory, "evening", EVENING, NEW)
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked and current(memory) == {NEW["text"]}
    memory.delete_source(evening)  # what is left of the newer fact was said before the other one
    assert current(memory) == {OLD["text"], NEW["text"]} and link(memory) == []


def test_an_older_fact_that_is_replaced_can_itself_replace_one(memory):
    first = {**OLD, "text": "The tide app runs on slate", "topic": "machine:slate:tide-app"}
    read(memory, "dawn", "2026-03-04T06:00:00.000Z", first)
    read(memory, "evening", EVENING, NEW)
    _, model = read(memory, "morning", MORNING, {**OLD, "supersedes": first["text"]})
    assert model.asked == [[(first["text"], OLD["text"]), (OLD["text"], NEW["text"])]]  # one request for both
    assert current(memory) == {NEW["text"]} and len(link(memory)) == 2


def test_the_newer_fact_that_contradicts_it_is_found_among_others(memory):
    others = [{**NEW, "text": f"The tide app has {number} replicas"} for number in range(2)]
    read(memory, "evening", EVENING, NEW, *others)
    _, model = read(memory, "morning", MORNING, OLD, approve=[(OLD["text"], NEW["text"])])
    assert len(model.asked) == 1 and (OLD["text"], NEW["text"]) in model.asked[0]
    assert link(memory) == [(NEW["text"], OLD["text"], "It moved.")]


def test_one_piece_asks_about_a_limited_number_and_proposals_come_first(memory):
    topics = [f"project:tide{number}:host" for number in range(CHECKS_PER_PIECE + 3)]
    read(memory, "dawn", "2026-03-04T06:00:00.000Z", {**OLD, "text": "Dawn", "topic": "project:dawn:host"})
    read(memory, "evening", EVENING, *({**NEW, "text": f"New {topic}", "topic": topic} for topic in topics))
    _, model = read(memory, "morning", MORNING, *({**OLD, "text": f"Old {topic}", "topic": topic} for topic in topics),
                    {**OLD, "text": "Day", "topic": "project:dawn:host", "supersedes": "Dawn"})
    assert sum(len(asked) for asked in model.asked) == CHECKS_PER_PIECE and max(map(len, model.asked)) == CHECKS_PER_REQUEST
    assert model.asked[0][0] == ("Dawn", "Day")


def test_a_failed_request_keeps_only_its_own_facts(memory):
    topics = [f"project:tide{number}:host" for number in range(CHECKS_PER_REQUEST + 1)]
    read(memory, "evening", EVENING, *({**NEW, "text": f"New {topic}", "topic": topic} for topic in topics))
    source = memory.capture("claude", "morning", f"[{MORNING}] user: morning")
    model = Model(*({**OLD, "text": f"Old {topic}", "topic": topic} for topic in topics))
    answer = model.confirm

    def fails_first(pairs):
        answers = answer(pairs)
        if len(model.asked) == 1:
            raise httpx.ReadTimeout("slow")
        return answers

    model.confirm = fails_first
    process_pending(memory, model)
    assert memory.source_status(source) == "done"
    assert current(memory) == {f"New {topic}" for topic in topics} | {f"Old {topic}" for topic in topics[:-1]}
    with memory.connect() as database:
        assert [tuple(row) for row in database.execute("SELECT pairs, approved, error FROM replacement_checks")] == [
            (CHECKS_PER_REQUEST, 0, "ReadTimeout"), (1, 1, None)]


def test_a_newer_fact_that_may_describe_an_earlier_time_replaces_nothing(memory):
    read(memory, "evening", EVENING, {**NEW, "occurred_at": None})
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_a_newer_fact_without_a_date_counts_when_it_says_that_it_holds_now(memory):
    now = {**NEW, "text": "The tide app now runs on juniper", "occurred_at": None}
    read(memory, "evening", EVENING, now)
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == [[(OLD["text"], now["text"])]] and current(memory) == {now["text"]}


def test_a_session_that_arrived_before_the_older_fact_was_said_is_not_read(memory):
    early, _ = read(memory, "evening", EVENING, NEW)
    with memory.connect() as database:  # its clock was wrong: it cannot have begun after it arrived
        database.execute("UPDATE sources SET recorded_at = '2026-03-04T08:00:00+00:00' WHERE id = ?", (early,))
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == [] and current(memory) == {OLD["text"], NEW["text"]}


def test_a_repeated_fact_needs_no_question(memory):
    read(memory, "dawn", "2026-03-04T06:00:00.000Z", OLD)
    read(memory, "evening", EVENING, NEW, approve=False)
    _, model = read(memory, "morning", MORNING, OLD)
    assert model.asked == []


def test_a_model_cannot_name_the_replacing_fact_itself(memory):
    read(memory, "evening", EVENING, NEW)
    read(memory, "morning", MORNING, {**OLD, "replaced_by": fact_id(memory, NEW), "outdated": True}, approve=False)
    assert current(memory) == {OLD["text"], NEW["text"]}


def test_company_facts_are_not_compared(memory):
    for name, at, fact in (("evening", EVENING, NEW), ("morning", MORNING, OLD)):
        memory.capture("claude", name, f"[{at}] user: {name}", "company")
        model = Model(fact)
        process_pending(memory, model, company_provider_approved=True)
        assert model.asked == []
    assert len(memory.recall(scope_id="company")) == 2
