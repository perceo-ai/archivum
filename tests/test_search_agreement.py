"""The owner's command that records and withdraws a member's agreement to company search."""
from datetime import datetime, timezone

import pytest

from archivum_v2 import search_agreement
from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts


@pytest.fixture
def memory(tmp_path, monkeypatch):
    memory = Memory(tmp_path / "brain.sqlite")
    for user in ("alice", "bob"):
        memory.upsert_user(user, user.title())
    monkeypatch.setenv("ARCHIVUM_DB", str(memory.path))
    return memory


def found(memory, author="alice"):
    return len(Transcripts(memory, ("company",)).search("lock", author=author, scope_id="company"))


def say(memory, key, author="alice"):
    chunks = [{"role": "user", "text": f"lock {key}", "at": datetime.now(timezone.utc).isoformat()}]
    memory.capture("claude", key, f"user: lock {key}", scope_id="company", author_id=author, session_id=key,
                   on_insert=Transcripts(memory, ("company",)).recorder(chunks, "company"))


def test_a_members_sessions_are_searchable_only_while_they_agree(memory, capsys):
    say(memory, "before")
    search_agreement.main(["agree", "alice"])
    say(memory, "agreed")
    say(memory, "bob", author="bob")
    assert (found(memory), found(memory, "bob")) == (1, 0)
    search_agreement.main(["withdraw", "alice"])
    say(memory, "withdrawn")
    assert found(memory) == 0
    search_agreement.main(["agree", "alice"])
    assert found(memory) == 0


def test_agreeing_twice_keeps_what_was_already_searchable(memory, capsys):
    search_agreement.main(["agree", "alice"])
    say(memory, "agreed")
    search_agreement.main(["agree", "alice"])
    assert found(memory) == 1
    assert "already" in capsys.readouterr().out


def test_the_list_names_who_agreed_and_since_when(memory, capsys):
    search_agreement.main(["agree", "alice"])
    capsys.readouterr()
    search_agreement.main(["list"])
    listed = capsys.readouterr().out
    assert listed.startswith("alice since 20") and "bob" not in listed


@pytest.mark.parametrize("handle", ["nobody", "owner", "bob"])
def test_only_an_active_member_can_agree(memory, handle, capsys):
    memory.upsert_user("bob", "Bob", state="disabled")
    with pytest.raises(SystemExit) as stopped:
        search_agreement.main(["agree", handle])
    assert stopped.value.code == 2 and Transcripts(memory).agreements() == {}


def test_a_disabled_members_agreement_can_be_withdrawn(memory, capsys):
    search_agreement.main(["agree", "bob"])
    memory.upsert_user("bob", "Bob", state="disabled")
    search_agreement.main(["withdraw", "bob"])
    assert Transcripts(memory).agreements() == {}


def test_withdrawing_for_a_mistyped_name_fails_loudly(memory, capsys):
    search_agreement.main(["agree", "alice"])
    with pytest.raises(SystemExit) as stopped:
        search_agreement.main(["withdraw", "alcie"])
    assert stopped.value.code == 2 and list(Transcripts(memory).agreements()) == ["alice"]


def test_a_missing_database_is_not_created(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARCHIVUM_DB", str(tmp_path / "typo.sqlite"))
    with pytest.raises(SystemExit):
        search_agreement.main(["list"])
    assert not (tmp_path / "typo.sqlite").exists()
