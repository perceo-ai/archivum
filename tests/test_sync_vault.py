"""scripts/sync_vault.py against real local Git repositories and the real API."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient

from archivum_v2 import vault, vault_api
from archivum_v2.api import create_app
from archivum_v2.memory import Memory

SCRIPT = Path(__file__).parent.parent / "scripts" / "sync_vault.py"
spec = importlib.util.spec_from_file_location("sync_vault", SCRIPT)
sync_vault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_vault)


class Repo:
    def __init__(self, root, namespace="hexera-brain"):
        self.root = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write(".archivum-vault.json", json.dumps({"namespace": namespace}))

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        identity = ["-c", "user.name=Alice Author", "-c", "user.email=alice@example.invalid"]
        return subprocess.run(["git", *identity, *args], cwd=self.root, env=env, capture_output=True, text=True, check=True).stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode())

    def commit(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    app = create_app(memory, lambda text, candidates: [], worker=False, vault={"company"})
    token = vault.issue_sync_client(memory, "hexera-brain", "company")["token"]
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as http:
        yield SimpleNamespace(memory=memory, http=http, app=app, repo=Repo(tmp_path / "vault"), tmp=tmp_path)


def command(world, *arguments):
    """The script as its own process, against this world's app on a real port."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(world.app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(world.repo.root), "--url", f"http://127.0.0.1:{listener.getsockname()[1]}", *arguments],
                              env={**os.environ, "ARCHIVUM_TOKEN": world.http.headers["Authorization"][7:], "LC_ALL": "C.UTF-8"}, capture_output=True, text=True)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def run(world, **options):
    return sync_vault.sync(options.pop("repo", world.repo).root, world.http, **options)


def found(world, query, scope_id="company"):
    return vault.search(world.memory, query, scope_id)


def paths(world):
    return list(vault.manifest(world.memory, {"namespace": "hexera-brain", "scope_id": "company"})["pages"])


def test_first_sync_then_edit_rename_and_delete_follow_git(world):
    repo = world.repo
    repo.write("patterns/queue-retry.md", "# Queue retry\n\nBack off with jitter.")
    repo.write("problems/stuck.md", "# Stuck jobs\n\nWorkers hang.")
    first = repo.commit()
    assert run(world)["updated"] == ["patterns/queue-retry.md", "problems/stuck.md"]
    hit = found(world, "jitter")[0]
    assert (hit["revision"], hit["attribution"]) == (first, "Alice Author")
    assert "example.invalid" not in json.dumps(hit)

    repo.write("problems/stuck.md", "# Stuck jobs\n\nRestart them.")
    second = repo.commit()
    assert run(world)["updated"] == ["problems/stuck.md"]
    assert not found(world, "hang") and found(world, "restart")[0]["revision"] == second
    assert found(world, "jitter")[0]["revision"] == first  # untouched pages keep the revision that wrote them

    repo.git("mv", "patterns/queue-retry.md", "patterns/backoff.md")
    repo.git("rm", "-q", "problems/stuck.md")
    third = repo.commit()
    result = run(world)
    assert (result["updated"], result["deleted"]) == (["patterns/backoff.md"], ["patterns/queue-retry.md", "problems/stuck.md"])
    assert [(hit["path"], hit["revision"]) for hit in found(world, "jitter")] == [("patterns/backoff.md", third)]
    assert found(world, "restart") == []


def test_syncing_again_changes_nothing(world):
    world.repo.write("patterns/a.md", "# A\n\ntoken: hunter2hunter2 is redacted on both sides\n\nTOKEN = x")
    world.repo.commit()
    world.http.headers["X-Test"] = "1"
    run(world)
    result = run(world)
    assert (result["updated"], result["deleted"]) == ([], [])


def test_only_committed_text_is_synced(world):
    world.repo.write("patterns/a.md", "# A\n\ncommitted")
    world.repo.commit()
    world.repo.write("patterns/a.md", "# A\n\nmarmalade draft")
    world.repo.write("patterns/new.md", "# marmalade")
    run(world)
    assert found(world, "committed") and not found(world, "marmalade")


def test_generated_templates_dotfiles_and_symlinks_are_not_pages(world):
    outside = world.tmp / "private.md"
    outside.write_text("# marmalade")
    for path in ("_generated/open-problems.md", "_templates/decision.md", ".obsidian/x.md", "README.md"):
        world.repo.write(path, "# marmalade")
    world.repo.write("patterns/image.png", b"\x89PNG")
    world.repo.write("patterns/ok.md", "# ok")
    (world.repo.root / "patterns" / "link.md").symlink_to(outside)
    world.repo.commit()
    result = run(world)
    assert (result["updated"], result["held"]) == (["patterns/ok.md"], [])
    assert paths(world) == ["patterns/ok.md"] and not found(world, "marmalade")


def test_a_page_that_cannot_be_synced_is_reported_and_keeps_its_old_version(world):
    world.repo.write("patterns/a.md", "# A\n\noriginal words")
    world.repo.commit()
    run(world)
    world.repo.write("patterns/a.md", "# A\n\nghp_" + "a" * 36)
    world.repo.write("patterns/b.md", b"\xff\xfe\x00")
    world.repo.write("patterns/c.md", "x" * (vault.PAGE_CHARS + 1))
    world.repo.write("decisions/copied.md", f"{vault.GENERATED_MARKER}\n# Open problems")
    world.repo.write("patterns/fine.md", "# Fine")
    world.repo.commit()
    result = run(world)
    assert {row["path"]: row["reason"] for row in result["held"]} == {
        "patterns/a.md": "looks like credentials", "patterns/b.md": "not UTF-8 text",
        "patterns/c.md": "too large", "decisions/copied.md": "generated by Archivum"}
    assert result["updated"] == ["patterns/fine.md"] and found(world, "original")


def commit_entries(repo, *entries):
    """Commit files under exact name bytes, which this machine's file system may not allow."""
    listing = b""
    for name, text in entries:
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo.root, input=text.encode(), capture_output=True, check=True).stdout.strip()
        listing += b"100644 " + blob + b"\t" + name + b"\0"
    subprocess.run(["git", "update-index", "-z", "--add", "--index-info"], cwd=repo.root, input=listing, check=True)
    repo.git("commit", "-qm", "exact names")


def test_a_badly_encoded_file_name_is_held_back_and_the_rest_syncs(world):
    world.repo.write("patterns/a.md", "# A\n\nedited words")
    world.repo.git("add", "-A")
    commit_entries(world.repo, (b"patterns/caf\xe9.md", "# Cafe"), (b"patterns/caf\xc3\xa9.md", "# Good accent"))
    result = run(world)
    assert result["updated"] == ["patterns/a.md", "patterns/caf\u00e9.md"] and found(world, "edited")
    assert [row["reason"] for row in result["held"]] == ["unsupported file name"]


def test_a_badly_encoded_name_can_be_printed(world):
    world.repo.git("add", "-A")
    commit_entries(world.repo, (b"patterns/caf\xe9.md", "# Cafe"))
    done = command(world, "--dry-run")
    assert done.returncode == 1 and "caf\\xe9.md" in done.stderr, done.stderr


@pytest.mark.parametrize("text", ["ya29." + "a0AfH6SMBx" * 3, "whsec_" + "MfKQ9r8GKYqrTwjU" * 2, "ASIA" + "IOSFODNN7EXAMPLE",
                                  "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF"])
def test_more_credential_shapes_hold_a_page_back(world, text):
    world.repo.write("patterns/a.md", f"# A\n\n{text}")
    world.repo.commit()
    assert run(world)["held"] == [{"path": "patterns/a.md", "reason": "looks like credentials"}]
    assert paths(world) == []


def test_a_credential_in_a_file_name_is_held_back_and_not_printed(world):
    secret = "ghp_" + "a1" * 18
    world.repo.write(f"patterns/{secret}.md", "# A")
    world.repo.commit()
    assert paths(world) == []
    done = command(world)
    assert done.returncode == 1 and "held back: patterns/[REDACTED]" in done.stderr and secret not in done.stdout + done.stderr


def test_altered_pages_are_reported_and_ordinary_code_is_not(world):
    world.repo.write("patterns/retry.md", "# Retry\n\n```py\nmax_retries = 5\n```")
    world.repo.write("problems/login.md", "# Login\n\nThe password `correct-horse` was wrong")
    world.repo.commit()
    result = run(world)
    assert (result["altered"], result["held"]) == (["problems/login.md"], [])
    assert "max_retries = 5" in found(world, "retry")[0]["text"]
    world.repo.write("patterns/new.md", "# New")
    world.repo.commit()
    assert run(world)["altered"] == []  # only the pages sent this time
    assert run(world)["updated"] == []


# History


def test_provenance_matches_git_through_merges_and_reverts(world):
    repo = world.repo
    for name in ("main", "side", "both", "back", "moved"):
        repo.write(f"patterns/{name}.md", f"# {name}\n\none\ntwo\nthree")
    base = repo.commit("base")
    repo.git("checkout", "-qb", "side")
    repo.write("patterns/side.md", "# side\n\nchanged on the side")
    repo.write("patterns/both.md", "# both\n\nside words")
    repo.git("mv", "patterns/moved.md", "patterns/renamed.md")
    repo.commit("side")
    repo.git("checkout", "-q", "main")
    repo.write("patterns/main.md", "# main\n\nchanged on main")
    repo.write("patterns/both.md", "# both\n\nmain words")
    repo.write("patterns/back.md", "# back\n\ntemporary")
    repo.commit("main")
    repo.write("patterns/back.md", "# back\n\none\ntwo\nthree")
    reverted = repo.commit("revert")
    subprocess.run(["git", "-c", "user.name=A", "-c", "user.email=a@example.invalid", "merge", "-q", "side"], cwd=repo.root, capture_output=True)
    repo.write("patterns/both.md", "# both\n\nsettled in the merge")
    merged = repo.commit("merge")
    repo.git("checkout", "-qb", "ignored", base)
    repo.write("patterns/side.md", "# side\n\nabandoned")
    repo.commit("abandoned")
    repo.git("checkout", "-q", "main")
    repo.git("-c", "user.name=A", "-c", "user.email=a@example.invalid", "merge", "-q", "-s", "ours", "-m", "keep ours", "ignored")
    run(world)
    with world.memory.connect() as database:
        stored = {row["path"]: (row["revision"], row["attribution"], row["committed_at"]) for row in database.execute("SELECT * FROM pages")}
    asked = {path: tuple(repo.git("log", "-1", "--format=%H%x00%an%x00%cI", "--", path).split("\0")) for path in stored}
    assert stored == asked and len(stored) == 5
    assert stored["patterns/both.md"][0] == merged and stored["patterns/back.md"][0] == reverted


@pytest.mark.parametrize("behind", [False, True])
def test_provenance_is_the_newest_commit_when_clocks_agree_to_the_second_or_run_behind(world, monkeypatch, behind):
    """Git lists history by date, so an ancestor can come before its descendant if its date is equal or later."""
    repo = world.repo
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T10:00:00Z")
    repo.write("patterns/back.md", "# back")
    base = repo.commit("base")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T09:00:00Z" if behind else "2026-01-01T10:00:00Z")
    repo.write("patterns/back.md", "# back\n\ntemporary")
    repo.commit("change")
    repo.write("patterns/back.md", "# back")
    reverted = repo.commit("revert")
    repo.write("patterns/later.md", "# later")
    repo.commit("later")
    repo.git("checkout", "-qb", "ignored", base)
    repo.write("patterns/other.md", "# other")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T10:00:01Z")
    repo.commit("abandoned")
    repo.git("checkout", "-q", "main")
    repo.git("-c", "user.name=A", "-c", "user.email=a@example.invalid", "merge", "-q", "-s", "ours", "-m", "keep ours", "ignored")
    assert repo.git("log", "-1", "--format=%H", "--", "patterns/back.md") == reverted
    run(world)
    with world.memory.connect() as database:
        assert database.execute("SELECT revision FROM pages WHERE path = 'patterns/back.md'").fetchone()[0] == reverted


def test_history_is_read_once_however_many_pages_there_are(world, monkeypatch):
    for number in range(40):
        world.repo.write(f"patterns/p{number}.md", f"# P{number}")
    world.repo.commit()
    commands, real = [], sync_vault.git
    monkeypatch.setattr(sync_vault, "git", lambda repo, *args, **options: commands.append(args) or real(repo, *args, **options))
    assert len(run(world)["updated"]) == 40
    assert sum("log" in args for args in commands) == 1 and len(commands) < 10


def test_unchanged_pages_follow_a_rewritten_history(world):
    world.repo.write("patterns/a.md", "# A\n\noriginal")
    old = world.repo.commit()
    run(world)
    world.repo.git("commit", "-q", "--amend", "-m", "rewritten")
    new = world.repo.git("rev-parse", "HEAD")
    run(world, force=True)
    assert found(world, "original")[0]["revision"] == new != old
    assert run(world)["updated"] == []


def test_too_many_changed_pages_are_refused_before_anything_is_sent(world, monkeypatch):
    monkeypatch.setattr(sync_vault, "SYNC_PAGES", 3)
    for number in range(4):
        world.repo.write(f"patterns/p{number}.md", f"# P{number}")
    world.repo.commit()
    with pytest.raises(sync_vault.SyncError, match="at most 3 changed pages"):
        run(world)
    assert paths(world) == []


def test_the_server_and_the_script_agree_on_the_page_limit():
    fields = vault_api.PageSync.model_json_schema()["properties"]
    assert fields["upserts"]["maxItems"] == fields["deletes"]["maxItems"] == sync_vault.SYNC_PAGES == 5000


def test_an_empty_note_does_not_stop_a_sync(world):
    world.repo.write("patterns/empty note.md", "")
    world.repo.commit()
    assert run(world)["updated"] == ["patterns/empty note.md"]
    assert found(world, "empty")[0]["title"] == "empty note"


def test_a_checkout_of_another_vault_is_refused_before_anything_is_sent(world):
    personal = Repo(world.tmp / "personal", namespace="owner-notes")
    personal.write("patterns/diary.md", "# marmalade")
    personal.commit()
    with pytest.raises(sync_vault.SyncError, match="owner-notes"):
        run(world, repo=personal)
    unnamed = Repo(world.tmp / "unnamed")
    unnamed.git("rm", "-q", "--cached", "--ignore-unmatch", ".archivum-vault.json")
    (unnamed.root / ".archivum-vault.json").unlink()
    unnamed.write("patterns/diary.md", "# marmalade")
    unnamed.commit()
    with pytest.raises(sync_vault.SyncError, match=".archivum-vault.json"):
        run(world, repo=unnamed)
    assert paths(world) == [] and not found(world, "marmalade")


def test_an_old_checkout_cannot_undo_newer_pages(world):
    world.repo.write("patterns/a.md", "# A\n\noriginal")
    old = world.repo.commit()
    world.repo.write("patterns/a.md", "# A\n\nimproved")
    world.repo.commit()
    run(world)
    world.repo.git("checkout", "-q", old)
    with pytest.raises(sync_vault.SyncError, match="does not contain"):
        run(world)
    assert found(world, "improved")
    assert run(world, force=True)["updated"] == ["patterns/a.md"]
    assert found(world, "original")


def test_dry_run_sends_nothing(world):
    world.repo.write("patterns/a.md", "# A")
    world.repo.commit()
    assert run(world, dry_run=True)["updated"] == ["patterns/a.md"]
    assert paths(world) == []


def test_command_line_reports_problems_with_a_failing_exit_code(world, monkeypatch, capsys):
    world.repo.write("patterns/a.md", "ghp_" + "a" * 36)
    world.repo.commit()
    monkeypatch.setenv("ARCHIVUM_TOKEN", "synthetic")
    monkeypatch.setattr(sync_vault.httpx, "Client", lambda **options: world.http)
    monkeypatch.setattr(type(world.http), "__exit__", lambda *args: None)
    assert sync_vault.main(["--repo", str(world.repo.root), "--url", "http://testserver"]) == 1
    output = capsys.readouterr()
    assert "patterns/a.md" in output.err and "ghp_" not in output.err + output.out


def test_credential_command_issues_a_working_token(world, monkeypatch, capsys):
    monkeypatch.setenv("ARCHIVUM_DB", str(world.memory.path))
    vault.main(["company", "second-vault"])
    token = capsys.readouterr().out.strip().splitlines()[-1]
    assert vault.sync_principal(world.memory, world.memory.authenticate(token))["namespace"] == "second-vault"
    with pytest.raises(SystemExit):
        vault.main(["private:owner", "second-vault"])
