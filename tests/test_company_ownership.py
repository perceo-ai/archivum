"""Who may replace or correct a company claim comes from its author and subject, never its wording."""
import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory

EARLY, LATE = "2026-01-01", "2026-02-01"


class Team:
    def __init__(self, path):
        self.memory = Memory(path / "brain.sqlite")
        for user in ("alice", "bob", "carol_x"):
            self.memory.upsert_user(user, user)
        self.http = TestClient(create_app(self.memory, lambda text, candidates: [], worker=False, company_capture_enabled=True))
        self.count = 0

    def says(self, author, text, topic, day=EARLY, replaces=None, **fields):
        self.count += 1
        source = self.memory.capture("claude", str(self.count), text, scope_id="company", author_id=author)
        self.memory.apply(source, [{"text": text, "topic": topic, "occurred_at": day, "supersedes": replaces, **fields}], scope_id="company")
        return next((fact["id"] for fact in self.facts() if fact["source_id"] == source), None)

    def facts(self):
        return self.memory.recall(limit=100, scope_id="company")

    def current(self):
        return {(fact["text"], fact["author_id"]) for fact in self.facts()}

    def corrects(self, user, fact_id, text="corrected"):
        token = self.memory.issue_client(user, "agent", scope_id="company", user_id=user)["token"]
        return self.http.post(f"/v1/facts/{fact_id}/correct", json={"text": text}, headers={"Authorization": f"Bearer {token}"}).status_code


@pytest.fixture
def team(tmp_path):
    return Team(tmp_path)


def test_a_later_claim_about_alice_by_bob_does_not_replace_hers(team):
    vim = team.says("alice", "Alice prefers vim", "person:alice:editor")
    team.says("bob", "Alice prefers emacs", "person:alice:editor", LATE, vim)
    assert team.current() == {("Alice prefers vim", "alice"), ("Alice prefers emacs", "bob")}


@pytest.mark.parametrize("topic", [None, "person:alice:home-city", "owner:home-city"])
def test_the_same_sentence_from_bob_does_not_take_over_alices_claim(team, topic):
    team.says("alice", "Lives in Austin", topic)
    team.says("bob", "Lives in Austin", topic, LATE)
    assert team.current() == {("Lives in Austin", "alice"), ("Lives in Austin", "bob")}
    assert all(len(fact["source_ids"]) == 1 for fact in team.facts())


def test_a_person_replaces_their_own_claim_and_what_others_said_about_them(team):
    vim = team.says("alice", "Alice prefers vim", "owner:editor")
    hearsay = team.says("bob", "Alice prefers nano", "person:alice:editor")
    team.says("alice", "Alice prefers helix", "owner:editor", LATE, vim)
    team.says("alice", "Alice never used nano", "person:alice:editor", LATE, hearsay)
    assert team.current() == {("Alice prefers helix", "alice"), ("Alice never used nano", "alice")}


def test_restating_ones_own_claim_does_not_duplicate_it(team):
    for topic in (None, "owner:editor"):
        team.says("alice", "Alice prefers vim", topic)
        team.says("alice", "Alice prefers vim", topic)
        team.says("alice", "Alice prefers vim", topic, LATE)
    assert len(team.facts()) == 2


def test_shared_project_facts_still_belong_to_everyone(team):
    limit = team.says("alice", "Retry limit is 3", "project:queue:retry")
    team.says("bob", "Retry limit is 3", "project:queue:retry")
    assert len(team.facts()) == 1 and len(team.facts()[0]["source_ids"]) == 2
    newer = team.says("bob", "Retry limit is 9", "project:queue:retry", LATE, limit)
    assert team.current() == {("Retry limit is 9", "bob")}
    assert team.corrects("alice", newer) == 200


def test_the_extractors_subject_makes_a_claim_personal_whatever_its_topic(team):
    vim = team.says("alice", "Prefers vim", "tool:vim:usage", subject="author")
    team.says("bob", "Prefers emacs", "tool:vim:usage", LATE, vim, subject="author")
    team.says("bob", "Bob's desk is in Austin", "person:alice:desk", subject="author")
    assert {(fact["topic"], fact["author_id"]) for fact in team.facts()} == {
        ("person:alice:vim-usage", "alice"), ("person:bob:vim-usage", "bob"), ("person:bob:desk", "bob")}
    assert team.corrects("bob", vim) == 403


def test_an_unknown_subject_is_treated_as_the_author(team):
    team.says("alice", "Someone prefers vim", "tool:vim:usage", subject="nobody")
    assert team.facts()[0]["topic"] == "person:alice:vim-usage"


def test_a_claim_about_someone_outside_the_team_keeps_their_name(team):
    role = team.says("alice", "Dana is the buyer at Acme", "person:dana:role", subject="Dana")
    assert team.facts()[0]["topic"] == "person:dana:role"
    assert team.corrects("bob", role) == 403


@pytest.mark.parametrize("author, topic", [
    ("owner", "owner:schedule"), ("owner", "person:owner:schedule"), ("alice", None), ("alice", "person:alice:editor"), ("alice", "person:dana:role"),
])
def test_a_member_cannot_correct_another_members_personal_claim(team, author, topic):
    claim = team.says(author, "A personal claim", topic)
    assert team.corrects("bob", claim) == 403
    assert team.corrects(author, claim) == 200


def test_the_subject_may_correct_what_someone_else_said(team):
    hearsay = team.says("bob", "Alice prefers emacs", "person:alice:editor")
    assert team.corrects("carol_x", hearsay) == 403
    assert team.corrects("alice", hearsay) == 200
    corrected = team.facts()[0]
    assert corrected["author_id"] == "alice"
    assert team.corrects("bob", corrected["id"]) == 403


def test_a_claim_filed_under_the_old_owner_topic_belongs_to_its_author(team):
    claim = team.says("alice", "Likes mornings", "owner:schedule")
    with team.memory.connect() as database:
        database.execute("UPDATE facts SET topic = 'owner:schedule', author_id = 'owner' WHERE id = ?", (claim,))
    assert team.corrects("bob", claim) == 403
    assert team.corrects("owner", claim) == 200


def test_a_handle_with_an_underscore_owns_its_claims(team):
    tea = team.says("carol_x", "Carol likes tea", "owner:drink")
    assert team.corrects("bob", tea) == 403
    assert team.corrects("carol_x", tea) == 200


def test_handles_that_would_share_topics_are_refused(team):
    with pytest.raises(ValueError, match="too similar"):
        team.memory.upsert_user("carol-x", "Another Carol")
    assert team.memory.upsert_user("carol_x", "Carol X")["display_name"] == "Carol X"


def test_members_whose_handles_were_already_similar_can_still_be_changed(team):
    with team.memory.connect() as database:  # as an earlier version allowed
        database.executemany("INSERT OR IGNORE INTO users(id, handle, display_name, state, workspace_role) VALUES (?, ?, 'Carol', 'active', 'member')",
                             [("carol_x", "carol_x"), ("carol-x", "carol-x")])
    for handle in ("carol_x", "carol-x"):
        assert team.memory.upsert_user(handle, "Carol", state="disabled")["state"] == "disabled"


def test_a_handle_that_is_a_vague_word_keeps_its_topic(team):
    team.memory.upsert_user("info", "Info")
    team.says("info", "Likes tea", "owner:drink")
    assert team.facts()[0]["topic"] == "person:info:drink"
