import time

import pytest

from archivum_v2.api import brief_text, process_pending
from archivum_v2.brief_order import is_progress, ordered
from archivum_v2.memory import Memory


@pytest.mark.parametrize("text", [
    "Orchard PR #93 is pushed at commit 8e2f6d1, all 412 tests pass, and CI is running.",
    "The owner was informed on 2026-07-12 that Orchard PR #93 is not merged or deployed.",
    "The review of Moonbase PR #12 was still running as of 2026-07-15.",
    "The Tidepool chat finished its turn and is waiting for approval.",
    "Orchard PR #81 was merged as commit 5d0e7aa on 2026-07-10.",
    "All 51 checks passed on PR #12 for the Copper Kettle project.",
    "Slow Radio PR #77 needed a rebase as of 2026-07-03.",
])
def test_what_is_progress_talk(text):
    assert is_progress(text)


@pytest.mark.parametrize("text", [
    "The owner approved merging Harbor Map PR #31.",
    "The owner gave standing approval to merge any Harbor Map pull request once its checks are green.",
    "The owner decided that Orchard PR #14 waits until the review is finished.",
    "Slow Radio checks must never run on the mac runners.",
    "Harbor Map 2.3 was deployed to juniper after PR #44 was merged.",
    "Orchard PR #93 broke the export, and 12 tests fail.",
    "CI on main was down on 2026-07-16.",
    "The old Copper Kettle branch was deleted on 2026-07-20.",
    "Moonbase PR #90 makes the file import refuse names longer than 80 characters; 133 tests pass.",
    "Tidepool uses squash merges.",
    "The nightly Lighthouse import reads its station list from marlin.",
    "According to Willow, the owner wants PR #12 to be merged.",
    # An order, what the owner did or said, an approval in other words, something undone, a plan and a habit.
    "Open PR #12 on 2026-08-03.",
    "Hold PR #12 until CI is green.",
    "The owner asked for the tests on PR #12 to pass again.",
    "The owner said that PR #12 is still open.",
    "Orchard PR #12 is good to go.",
    "Orchard PR #12 passed its review.",
    "Orchard PR #12 was reverted.",
    "3 of 412 tests pass on Orchard PR #12.",
    "The review of PR #12 is on 2026-08-03.",
    "Orchard tests pass on Windows.",
    "Orchard's CI is running on pull requests.",
    "Ada Example passed 3 tests on 2026-07-01.",
])
def test_what_is_not(text):
    assert not is_progress(text)


def test_a_test_in_the_owners_life_is_no_progress_talk():
    assert is_progress("All 3 tests passed on 2026-07-01.", "project:orchard:tests")
    assert not is_progress("All 3 tests passed on 2026-07-01.", "owner:driving-licence")


def shown(*texts, query=""):
    return [(fact["text"], labels) for fact, labels in ordered([{"id": number, "text": text} for number, text in enumerate(texts)], query)]


def test_progress_talk_comes_last_and_nothing_is_lost():
    progress, rule = "Orchard PR #93 is pushed and 412 tests pass.", "The owner wants pushes to be batched."
    assert shown(progress, rule, "Orchard runs on juniper.") == [(rule, []), ("Orchard runs on juniper.", []), (progress, [])]
    assert shown(progress, rule, query="orchard") == [(rule, []), (progress, [])]


def test_who_asks_about_a_pull_request_gets_it_first():
    progress, rule = "Orchard PR #93 is pushed and 412 tests pass.", "The owner wants pushes to be batched."
    assert shown(progress, rule, query="is orchard PR #93 pushed")[0] == (progress, [])


def test_the_same_rule_for_numbered_parts_is_shown_once_and_names_them():
    text = "The Lantern rewrite work package WP-0{} must keep one Rust module per screen."
    assert shown(*(text.format(number) for number in (6, 5, 4))) == [(text.format(6), ["WP-05", "WP-04"])]


def test_the_same_words_are_shown_once():
    first = "The Slow Radio pushes go to the main branch."
    assert shown(first, "Slow Radio pushes go to main branch") == [(first, [])]


def test_the_same_words_on_two_days_are_two_events():
    facts = [{"id": day, "text": "The owner went to the dentist.", "occurred_at": day} for day in ("2026-02-10", "2026-08-11")]
    assert len(ordered(facts)) == 2


@pytest.mark.parametrize("one, other", [
    ("Harbor Map listens on port 9000 on the machine basalt.", "Harbor Map listens on port 9100 on the machine basalt."),
    ("Never deploy Harbor Map to juniper on Fridays.", "Never deploy Night Train to juniper on Fridays."),
    ("The Orchard backups moved from basalt to juniper.", "The Orchard backups moved from juniper to basalt."),
    ("The owner went to the dentist Dr Example on 2026-02-10.", "The owner went to the dentist Dr Example on 2026-08-11."),
    ("Tidepool pull requests may be merged by the assistant only if reviewed.", "Tidepool pull requests may be merged by the assistant if reviewed."),
    ("Orchard deploys never need approval from the owner on weekdays.", "Orchard deploys need approval from the owner on weekdays."),
    ("According to Willow, the owner wants every Orchard pull request squashed before merging into main.",
     "The owner wants every Orchard pull request squashed before merging into main."),
    ("The Orchard key isn't stored on basalt.", "The Orchard key is stored on basalt."),
    ("Orchard copies its files from basalt.", "Orchard copies its files to basalt."),
    ("Orchard was hosted on basalt.", "Orchard is hosted on basalt."),
    ("Orchard keeps backups for > 30 days.", "Orchard keeps backups for < 30 days."),
    ("The Orchard disk costs $5.", "The Orchard disk costs €5."),
    ("The owner may merge Orchard.", "The agent may merge Orchard."),
    ("Orchard needs Ada and Willow to agree.", "Orchard needs Ada or Willow to agree."),
    ("The machine vm-100 must never be restarted.", "The machine vm-101 must never be restarted."),
    ("Orchard may use GPT-4 for summaries.", "Orchard may use GPT-5 for summaries."),
    ("Orchard is probably hosted on basalt.", "Orchard is hosted on basalt."),
    ("Work package WP-01 must be finished and reviewed before WP-02 begins.", "Work package WP-02 must be finished and reviewed before WP-03 begins."),
])
def test_facts_that_differ_are_both_shown(one, other):
    assert len(shown(one, other)) == len(shown(other, one)) == 2


def test_the_brief_shows_a_rule_older_than_much_progress_talk_and_recall_finds_all(tmp_path):
    memory = Memory(tmp_path / "test.sqlite")
    memory.capture("claude", "note", "a note")
    facts = [{"text": "The owner wants pushes for Orchard to be batched.", "topic": "project:orchard:push-style"}]
    facts += [{"text": f"Orchard PR #{number} is pushed and all {number + 300} tests pass.", "topic": "project:orchard:status"} for number in range(60)]
    process_pending(memory, lambda text, known: facts)
    lines = [line for line in brief_text(memory, q="orchard", repo="orchard").splitlines() if line.startswith("- ")]
    assert "batched" in lines[0] and len(lines) == 10
    assert len(memory.recall(limit=100)) == 61
    assert "PR #41 " in brief_text(memory, q="is Orchard PR #41 pushed", repo="orchard")


@pytest.mark.parametrize("part", ["PR #1 ", "waiting for the ", "a1", "not merged or ", "12 of 12 ", "PR #1, #2 and "])
def test_the_time_grows_with_length_only(part):
    began = time.perf_counter()
    is_progress(part * 5000)
    assert time.perf_counter() - began < 1
