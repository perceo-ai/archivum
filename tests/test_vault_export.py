"""The company-only `_generated/` export and the script that writes it into a checkout."""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import vault, vault_export
from archivum_v2.api import create_app
from archivum_v2.memory import Memory
from archivum_v2.records import Records
from archivum_v2.transcripts import Transcripts
from test_sync_vault import Repo

spec = importlib.util.spec_from_file_location("export_vault", Path(__file__).parent.parent / "scripts/export_vault.py")
export_vault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export_vault)


def record(memory, text, scope_id="company", author="alice", project="billing", **fact):
    project_id = memory.project(project)["id"] if project else None
    source = memory.capture("test", text, "synthetic", scope_id=scope_id, author_id=author, project_id=project_id)
    memory.apply(source, [{"text": text, "occurred_at": "2026-12-20", **fact}])


@pytest.fixture
def world(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    for slug in ("billing", "search"):
        memory.upsert_project(slug, slug.title())
    transcripts = Transcripts(memory, {"private", "company"})
    records = Records(memory, transcripts)
    own = {"scope_id": "company", "author_id": "alice"}
    drift = records.add_problem("Search index drifts after worker restart", "search", **own)
    records.add_fix("Rebuild the index on startup", drift["id"], **own)
    records.add_problem("Billing index drifts after worker restart", "billing", **own)
    dropped = records.add_problem("Webhooks were dropped", "billing", **own)
    records.add_fix("Queue webhooks before replying", dropped["id"], confirmed=True, **own)
    records.add_problem("The wiki is stale", "", **own)
    record(memory, "Billing uses one queue", kind="decision")
    record(memory, "The office is in Austin", project=None)
    app = create_app(memory, lambda text, candidates: [], worker=False, transcripts=transcripts, vault={"private", "company"})
    with TestClient(app) as http:
        vault.issue_sync_client(memory, "hexera-brain", "company", "alice")
        git = Repo(tmp_path / "vault")
        git.commit()
        yield SimpleNamespace(memory=memory, records=records, http=http, git=git, repo=git.root)


def exported(world):
    return vault_export.export(world.memory, world.records)


def client(world, scope_id="company"):
    reader = world.memory.issue_client("reader", "agent", scope_id=scope_id)
    world.memory.set_permission(reader["id"], "sessions", True, scope_id=scope_id)
    world.http.headers["Authorization"] = "Bearer " + reader["token"]
    return world.http


def test_open_problems_come_from_the_records_with_their_fixes(world):
    files, today = exported(world), datetime.now(timezone.utc).date().isoformat()
    assert set(files) == {"_generated/open-problems.md", "_generated/company.md", "_generated/summaries/billing.md", "_generated/summaries/search.md"}
    billing = (f"- Billing index drifts after worker restart (alice, {today})\n"
               f"  - Similar fix in search, not proven here: Rebuild the index on startup (alice, {today})\n")
    assert files["_generated/open-problems.md"] == (
        f"{vault.GENERATED_MARKER}\n# Open problems\n\n{vault_export.NOTICE}\n\n"
        f"## Billing\n\n{billing}\n"
        f"## Search\n\n- Search index drifts after worker restart (alice, {today})\n"
        f"  - Fix tried: Rebuild the index on startup (alice, {today})\n\n"
        f"## No project\n\n- The wiki is stale (alice, {today})\n")
    summary = files["_generated/summaries/billing.md"]
    assert f"## Open problems\n\n{billing}" in summary and "## Decisions\n\n- Billing uses one queue" in summary
    assert "## Fixes\n\n- Queue webhooks before replying" in summary
    assert "Webhooks were dropped" not in "".join(files.values())
    assert "The office is in Austin" in files["_generated/company.md"]


def test_a_reopened_problem_returns_and_a_resolved_one_leaves(world):
    dropped = [problem for problem in world.records.problems(scope_id="company") if problem["text"] == "Webhooks were dropped"][0]
    world.records.set_status(dropped["id"], "open", scope_id="company", author_id="alice")
    assert "- Webhooks were dropped" in exported(world)["_generated/open-problems.md"]
    world.records.set_status(dropped["id"], "resolved", scope_id="company", author_id="alice")
    assert "Webhooks were dropped" not in "".join(exported(world).values())


def test_every_open_problem_is_exported(world):
    for number in range(120):  # the records API lists at most 100 at a time
        record(world.memory, f"numbered problem {number}.", kind="problem", status="open")
    assert exported(world)["_generated/open-problems.md"].count("numbered problem") == 120


def test_without_problem_records_the_export_has_no_problems(world):
    """Records share session search's switch, so an audience without it has none to export."""
    files = vault_export.export(world.memory, Records(world.memory, Transcripts(world.memory, {"private"})))
    assert "_generated/open-problems.md" not in files
    assert "drifts" not in "".join(files.values()) and "Billing uses one queue" in files["_generated/summaries/billing.md"]


def test_corrected_facts_leave_the_export(world):
    fact = [fact for fact in world.memory.recall("Austin", scope_id="company")][0]
    world.memory.correct(fact["id"], "The office is in Lisbon", scope_id="company", author_id="alice")
    text = "".join(exported(world).values())
    assert "Lisbon" in text and "Austin" not in text


def test_private_data_never_changes_the_export(world):
    before = exported(world)
    world.memory.upsert_project("diary", "Marmalade diary")
    for project in ("billing", "diary", None):
        record(world.memory, f"marmalade problem {project}", scope_id="private:owner", author="owner", project=project, kind="problem", status="open")
        record(world.memory, f"marmalade fact {project}", scope_id="private:alice", project=project)
    for project in ("billing", ""):  # as close to the company's records as can be, so any link across would show
        close = world.records.add_problem("Billing index drifts after worker restart marmalade", project)
        world.records.add_fix("marmalade rebuild the index drifts after worker restart", close["id"], confirmed=True)
    world.memory.store_summary("project:billing", "marmalade summary", [])
    owner = vault.issue_sync_client(world.memory, "owner-notes", "private:owner")
    principal = vault.sync_principal(world.memory, world.memory.authenticate(owner["token"]))
    vault.sync(world.memory, principal, "r1", None, [{"path": "problems/invoices.md", "text": "# Open problems\n\nmarmalade [[billing]]", "revision": "r1"}], [])
    assert exported(world) == before


def test_only_a_company_reader_can_export(world):
    assert client(world).get("/v1/vault/export").status_code == 200
    assert client(world, "private:owner").get("/v1/vault/export").status_code == 403
    world.http.headers["Authorization"] = "Bearer " + vault.issue_sync_client(world.memory, "hexera-brain", "company")["token"]
    assert world.http.get("/v1/vault/export").status_code == 403
    for audiences in ((), {"private"}):
        off = TestClient(create_app(world.memory, lambda text, candidates: [], worker=False, vault=audiences))
        token = world.memory.issue_client("reader", "agent", scope_id="company")["token"]
        assert off.get("/v1/vault/export", headers={"Authorization": f"Bearer {token}"}).status_code == 404


def test_a_reader_without_access_to_records_cannot_export(world):
    """The export holds problems and fixes, which agents need the sessions permission to read."""
    world.git.write("_generated/open-problems.md", f"{vault.GENERATED_MARKER}\n# Open problems")
    world.git.commit()
    for permissions in ((), ("pages",)):
        reader = world.memory.issue_client("reader", "agent", scope_id="company")
        for permission in permissions:
            world.memory.set_permission(reader["id"], permission, True, scope_id="company")
        world.http.headers["Authorization"] = "Bearer " + reader["token"]
        with pytest.raises(export_vault.SyncError, match="403: .*sessions"):
            export_vault.export(world.repo, world.http)
    assert (world.repo / "_generated" / "open-problems.md").is_file()


@pytest.mark.parametrize("text", ["![x](https://evil.example/p.png)", "\\![x](https://evil.example/p.png)", "![[secret note]]", "<img src=https://evil.example/p.png>",
                                  "<iframe src='https://evil.example'>", "![x][r]"])
def test_a_fact_cannot_make_obsidian_load_anything(world, text):
    record(world.memory, f"Look {text} here", kind="decision")
    written = exported(world)["_generated/summaries/billing.md"].split("## Decisions", 1)[1]
    assert "Look " in written and "![" not in written and "<" not in written


def test_a_fact_cannot_add_headings_to_the_export(world):
    record(world.memory, "line one\n# Injected\n---\nline two", kind="problem")
    text = exported(world)["_generated/open-problems.md"]
    assert "- line one # Injected --- line two (alice, " in text


def files_in(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file() and ".git" not in path.parts}


def test_script_writes_only_generated_files_and_removes_stale_ones(world):
    generated = world.repo / "_generated"
    world.git.write("_generated/summaries/old.md", f"{vault.GENERATED_MARKER}\n# Old")
    world.git.write("_generated/mine.md", "written by hand")
    world.git.write("decisions/a.md", "# A")
    world.git.commit()
    result = export_vault.export(world.repo, client(world))
    assert result["removed"] == ["_generated/summaries/old.md"] and len(result["written"]) == 4
    assert (generated / "mine.md").read_text() == "written by hand" and (world.repo / "decisions" / "a.md").read_text() == "# A"
    assert "Billing index drifts" in (generated / "open-problems.md").read_text()
    assert export_vault.export(world.repo, client(world)) == {"written": [], "removed": []}  # before and after committing
    world.git.commit()
    assert export_vault.export(world.repo, client(world)) == {"written": [], "removed": []}


OPEN = "_generated/open-problems.md"


def edited(world):
    (world.repo / OPEN).write_text(f"{vault.GENERATED_MARKER}\n# Open problems\n\nmy notes")


def edited_and_hidden_from_git_status(world):
    edited(world)
    world.git.git("update-index", "--assume-unchanged", OPEN)


def edited_and_staged(world):
    edited(world)
    world.git.git("add", "-A")


def edited_in_another_encoding(world):
    (world.repo / OPEN).write_bytes(f"{vault.GENERATED_MARKER}\n".encode() + b"caf\xe9")


def ignored(world):
    world.git.write(".gitignore", "_generated/\n")
    world.git.git("rm", "-rq", "--cached", "_generated")
    world.git.commit()


def committed_by_hand(world):
    (world.repo / OPEN).write_text("# My own list")
    world.git.commit()


def a_folder(world):
    (world.repo / OPEN).unlink()
    world.git.write(f"{OPEN}/mine.md", "# Mine")
    world.git.commit()


@pytest.mark.parametrize("change", [edited, edited_and_hidden_from_git_status, edited_and_staged, edited_in_another_encoding, ignored, committed_by_hand, a_folder])
def test_an_export_that_would_lose_work_is_refused_and_changes_nothing(world, change):
    export_vault.export(world.repo, client(world))
    world.git.commit()
    world.records.add_problem("Something new", "billing", scope_id="company", author_id="alice")
    change(world)
    before = files_in(world.repo)
    with pytest.raises(export_vault.SyncError, match=OPEN):
        export_vault.export(world.repo, client(world))
    assert files_in(world.repo) == before


def test_an_edited_stale_file_is_not_deleted(world):
    for path in ("old", "older"):
        world.git.write(f"_generated/summaries/{path}.md", f"{vault.GENERATED_MARKER}\n# Old")
    world.git.commit()
    world.git.write("_generated/summaries/old.md", f"{vault.GENERATED_MARKER}\n# Old\n\nmy notes")
    before = files_in(world.repo)
    with pytest.raises(export_vault.SyncError, match="_generated/summaries/old.md") as refused:
        export_vault.export(world.repo, client(world))
    assert "older.md" not in str(refused.value) and files_in(world.repo) == before


def test_a_committed_edit_is_replaced_because_git_keeps_it(world):
    export_vault.export(world.repo, client(world))
    edited(world)
    kept = world.git.commit()
    assert export_vault.export(world.repo, client(world))["written"] == [OPEN]
    assert "my notes" in world.git.git("show", f"{kept}:{OPEN}")


def test_windows_line_endings_are_not_an_edit(world):
    export_vault.export(world.repo, client(world))
    world.git.commit()
    (world.repo / OPEN).write_bytes((world.repo / OPEN).read_bytes().replace(b"\n", b"\r\n"))
    world.records.add_problem("Something new", "billing", scope_id="company", author_id="alice")
    assert OPEN in export_vault.export(world.repo, client(world))["written"]


def test_export_does_not_write_through_a_hard_link(world, tmp_path):
    export_vault.export(world.repo, client(world))
    world.git.commit()
    outside = tmp_path / "outside.md"
    os.link(world.repo / OPEN, outside)
    before = outside.read_bytes()
    world.records.add_problem("Something new", "billing", scope_id="company", author_id="alice")
    export_vault.export(world.repo, client(world))
    assert outside.read_bytes() == before and b"Something new" in (world.repo / OPEN).read_bytes()


def test_an_interrupted_export_does_not_block_the_next(world, monkeypatch):
    def killed(*_):
        raise KeyboardInterrupt

    record(world.memory, "Billing retries twice")
    left = world.repo / "_generated" / "summaries" / ".billing.md.new"  # what an export killed outright leaves behind
    left.parent.mkdir(parents=True, exist_ok=True)
    left.write_text("half")
    with monkeypatch.context() as patch:
        patch.setattr(export_vault.os, "replace", killed)
        with pytest.raises(KeyboardInterrupt):
            export_vault.export(world.repo, client(world))
    assert [path.name for path in (world.repo / "_generated").rglob("*.new")] == [left.name]  # stopping it leaves nothing
    export_vault.export(world.repo, client(world))
    assert "Billing retries twice" in (left.parent / "billing.md").read_text()


@pytest.mark.parametrize("namespace", ["owner-notes", "never-registered"])
def test_company_text_is_not_written_into_another_vault(world, tmp_path, namespace):
    vault.issue_sync_client(world.memory, "owner-notes", "private:owner")
    other = Repo(tmp_path / "other", namespace=namespace)
    other.commit()
    with pytest.raises(export_vault.SyncError, match=namespace):
        export_vault.export(other.root, client(world))
    assert list(files_in(other.root)) == [".archivum-vault.json"]


def test_a_folder_that_is_not_a_vault_is_refused(world, tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(export_vault.SyncError):
        export_vault.export(tmp_path / "plain", client(world))
    assert list((tmp_path / "plain").iterdir()) == []


@pytest.mark.parametrize("path", ["../escape.md", "decisions/a.md", "_generated/../a.md", "/tmp/a.md", "_generated/a.sh"])
def test_script_refuses_paths_outside_the_generated_folder(world, path):
    answer = SimpleNamespace(is_success=True, json=lambda: {"namespaces": ["hexera-brain"], "files": {path: f"{vault.GENERATED_MARKER}\nx"}})
    with pytest.raises(export_vault.SyncError, match="not a generated file"):
        export_vault.export(world.repo, SimpleNamespace(get=lambda url: answer))
    assert list(files_in(world.repo)) == [".archivum-vault.json"]


def test_script_refuses_a_linked_generated_folder(world, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (world.repo / "_generated").symlink_to(outside)
    with pytest.raises(export_vault.SyncError, match="is a link"):
        export_vault.export(world.repo, client(world))
    assert list(outside.iterdir()) == []


def test_the_template_is_a_complete_vault():
    template = Path(__file__).parent.parent / "vault-template"
    assert json.loads((template / ".archivum-vault.json").read_text())["namespace"] == "hexera-brain"
    for folder, kind in vault.KINDS.items():
        assert (template / folder).is_dir() and (template / "_templates" / f"{kind}.md").is_file()
    json.loads((template / ".obsidian" / "app.json").read_text())
    assert json.loads((template / ".obsidian" / "templates.json").read_text())["folder"] == "_templates"
