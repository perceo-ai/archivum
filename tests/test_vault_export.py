"""The company-only `_generated/` export and the script that writes it into a checkout."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import vault, vault_export
from archivum_v2.api import create_app
from archivum_v2.memory import Memory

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
    record(memory, "Invoices time out under load", kind="problem", status="open")
    record(memory, "Search index drifts", project="search", kind="problem")
    record(memory, "Webhooks were dropped", kind="problem", status="resolved")
    record(memory, "Retry with jitter", kind="fix")
    record(memory, "Billing uses one queue", kind="decision")
    record(memory, "The office is in Austin", project=None)
    app = create_app(memory, lambda text, candidates: [], worker=False, vault={"private", "company"})
    with TestClient(app) as http:
        yield SimpleNamespace(memory=memory, http=http, repo=tmp_path / "vault")


def client(world, scope_id="company"):
    world.http.headers["Authorization"] = "Bearer " + world.memory.issue_client("reader", "agent", scope_id=scope_id)["token"]
    return world.http


def test_open_problems_and_project_summaries_are_exported(world):
    files = vault_export.export(world.memory)
    assert set(files) == {"_generated/open-problems.md", "_generated/company.md", "_generated/summaries/billing.md", "_generated/summaries/search.md"}
    assert files["_generated/open-problems.md"] == (
        f"{vault.GENERATED_MARKER}\n# Open problems\n\n{vault_export.NOTICE}\n\n"
        "## Billing\n\n- Invoices time out under load (alice, 2026-12-20)\n\n"
        "## Search\n\n- Search index drifts (alice, 2026-12-20)\n")
    billing = files["_generated/summaries/billing.md"]
    assert "## Decisions\n\n- Billing uses one queue" in billing and "## Fixes\n\n- Retry with jitter" in billing
    assert "Webhooks were dropped" not in "".join(files.values())
    assert "The office is in Austin" in files["_generated/company.md"]


def test_corrected_facts_leave_the_export(world):
    fact = [fact for fact in world.memory.recall("Austin", scope_id="company")][0]
    world.memory.correct(fact["id"], "The office is in Lisbon", scope_id="company", author_id="alice")
    text = "".join(vault_export.export(world.memory).values())
    assert "Lisbon" in text and "Austin" not in text


def test_private_data_never_changes_the_export(world):
    before = vault_export.export(world.memory)
    world.memory.upsert_project("diary", "Marmalade diary")
    for project in ("billing", "diary", None):
        record(world.memory, f"marmalade problem {project}", scope_id="private:owner", author="owner", project=project, kind="problem", status="open")
        record(world.memory, f"marmalade fact {project}", scope_id="private:alice", project=project)
    record(world.memory, "Invoices time out under load", scope_id="private:owner", author="owner", kind="problem", status="resolved")
    world.memory.store_summary("project:billing", "marmalade summary", [])
    owner = vault.issue_sync_client(world.memory, "owner-notes", "private:owner")
    principal = vault.sync_principal(world.memory, world.memory.authenticate(owner["token"]))
    vault.sync(world.memory, principal, "r1", None, [{"path": "problems/invoices.md", "text": "# Open problems\n\nmarmalade [[billing]]", "revision": "r1"}], [])
    assert vault_export.export(world.memory) == before


def test_only_a_company_reader_can_export(world):
    assert client(world).get("/v1/vault/export").status_code == 200
    assert client(world, "private:owner").get("/v1/vault/export").status_code == 403
    world.http.headers["Authorization"] = "Bearer " + vault.issue_sync_client(world.memory, "hexera-brain", "company")["token"]
    assert world.http.get("/v1/vault/export").status_code == 403
    for audiences in ((), {"private"}):
        off = TestClient(create_app(world.memory, lambda text, candidates: [], worker=False, vault=audiences))
        token = world.memory.issue_client("reader", "agent", scope_id="company")["token"]
        assert off.get("/v1/vault/export", headers={"Authorization": f"Bearer {token}"}).status_code == 404


def test_a_fact_cannot_add_headings_to_the_export(world):
    record(world.memory, "line one\n# Injected\n---\nline two", kind="problem")
    text = vault_export.export(world.memory)["_generated/open-problems.md"]
    assert "- line one # Injected --- line two (alice, 2026-12-20)" in text


def test_script_writes_only_generated_files_and_removes_stale_ones(world):
    generated = world.repo / "_generated"
    (generated / "summaries").mkdir(parents=True)
    (generated / "summaries" / "old.md").write_text(f"{vault.GENERATED_MARKER}\n# Old")
    (generated / "mine.md").write_text("written by hand")
    (world.repo / "decisions").mkdir()
    (world.repo / "decisions" / "a.md").write_text("# A")
    result = export_vault.export(world.repo, client(world))
    assert result["removed"] == ["_generated/summaries/old.md"] and len(result["written"]) == 4
    assert (generated / "mine.md").read_text() == "written by hand" and (world.repo / "decisions" / "a.md").read_text() == "# A"
    assert "Invoices time out" in (generated / "open-problems.md").read_text()
    assert export_vault.export(world.repo, client(world)) == {"written": [], "removed": []}


@pytest.mark.parametrize("path", ["../escape.md", "decisions/a.md", "_generated/../a.md", "/tmp/a.md", "_generated/a.sh"])
def test_script_refuses_paths_outside_the_generated_folder(world, path):
    world.repo.mkdir()
    answer = SimpleNamespace(is_success=True, json=lambda: {"files": {path: f"{vault.GENERATED_MARKER}\nx"}})
    with pytest.raises(export_vault.SyncError):
        export_vault.export(world.repo, SimpleNamespace(get=lambda url: answer))
    assert list(world.repo.rglob("*")) == []


def test_script_refuses_a_linked_generated_folder(world, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    world.repo.mkdir()
    (world.repo / "_generated").symlink_to(outside)
    with pytest.raises(export_vault.SyncError):
        export_vault.export(world.repo, client(world))
    assert list(outside.iterdir()) == []


def test_the_template_is_a_complete_vault():
    template = Path(__file__).parent.parent / "vault-template"
    assert json.loads((template / ".archivum-vault.json").read_text())["namespace"] == "hexera-brain"
    for folder, kind in vault.KINDS.items():
        assert (template / folder).is_dir() and (template / "_templates" / f"{kind}.md").is_file()
    json.loads((template / ".obsidian" / "app.json").read_text())
    assert json.loads((template / ".obsidian" / "templates.json").read_text())["folder"] == "_templates"
