"""scripts/sync_vault.py against real local Git repositories and the real API."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import vault
from archivum_v2.api import create_app
from archivum_v2.memory import Memory

spec = importlib.util.spec_from_file_location("sync_vault", Path(__file__).parent.parent / "scripts/sync_vault.py")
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
