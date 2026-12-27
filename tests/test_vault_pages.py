"""The vault page store: scoped sync, heading search, renames, tombstones and schema version 6."""
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from archivum_v2 import memory as memory_module
from archivum_v2 import migrations, vault
from archivum_v2.memory import Memory

DECISION = """---
project: billing
tags: [queues]
---
# Retry failed invoices

We retry with [[patterns/queue-retry|the queue pattern]] and never page anyone.

## Consequences

Invoices can arrive an hour late.
"""
PATTERN = """# Queue retry

Exponential backoff with jitter.

## When not to reuse

Never for payments that are not idempotent.
"""


def page(path, text, revision="r1", **extra):
    return {"path": path, "text": text, "revision": revision, **extra}


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    for handle in ("alice", "bob"):
        memory.upsert_user(handle, handle.title())
    for slug in ("billing", "search"):
        memory.upsert_project(slug, slug.title())
    return memory


@pytest.fixture
def company(memory):
    return principal(memory, "company", "hexera-brain", "alice")


@pytest.fixture
def private(memory):
    return principal(memory, "private:owner", "owner-notes", "owner")


def principal(memory, scope_id, namespace, user_id):
    issued = vault.issue_sync_client(memory, namespace, scope_id, user_id)
    return vault.sync_principal(memory, memory.authenticate(issued["token"]))


def sync(memory, who, upserts=(), deletes=(), revision="r1", base=None):
    return vault.sync(memory, who, revision=revision, base=base, upserts=list(upserts), deletes=list(deletes))


def found(memory, query, scope_id="company", **options):
    return vault.search(memory, query, scope_id=scope_id, **options)


# Indexing


def test_pages_are_indexed_by_heading_with_provenance(memory, company):
    sync(memory, company, [page("decisions/retry-invoices.md", DECISION, "abc123", attribution="Alice A", committed_at="2026-12-20T10:00:00+00:00")])
    hit = found(memory, "invoices late")[0]
    assert hit["heading"] == "Retry failed invoices > Consequences"
    assert hit["text"] == "Invoices can arrive an hour late."
    assert (hit["path"], hit["title"], hit["kind"], hit["project"]) == ("decisions/retry-invoices.md", "Retry failed invoices", "decision", "billing")
    assert (hit["revision"], hit["attribution"], hit["committed_at"]) == ("abc123", "Alice A", "2026-12-20T10:00:00+00:00")
    assert (hit["namespace"], hit["author_id"], hit["type"], hit["trust"]) == ("hexera-brain", "alice", "page", "untrusted")


def test_headings_inside_code_fences_do_not_split_a_section():
    text = "# Deploy\n\n```sh\n# not a heading\nmake\n```\n\nafter\n## Rollback\nrevert"
    assert [(s["heading"], "not a heading" in s["text"]) for s in vault.sections(text)] == [("Deploy", True), ("Deploy > Rollback", False)]


def test_windows_line_endings_keep_their_frontmatter():
    parsed = vault.parse_page("decisions/retry.md", DECISION.replace("\n", "\r\n"))
    assert (parsed["project"], parsed["title"]) == ("billing", "Retry failed invoices")


def test_text_before_the_first_heading_is_kept():
    assert vault.sections("intro words\n# One\nbody")[0] == {"heading": "", "text": "intro words"}


def test_page_text_is_redacted_before_storage(memory, company):
    secret = "ghp_" + "a" * 36
    sync(memory, company, [page("problems/leak.md", f"# Leak\n\nThe value was {secret} in the log")])
    assert found(memory, "leak")[0]["text"] == "The value was [REDACTED] in the log"
    with memory.connect() as database:
        assert not [line for line in database.iterdump() if secret in line]


def test_ordinary_code_is_kept_and_altered_pages_are_named(memory, company):
    code = "# Retry\n\n```py\nmax_retries = 5\n```"
    result = sync(memory, company, [page("patterns/retry.md", code), page("problems/leak.md", "# Leak\n\npassword: Tr0ub4dor")])
    assert "max_retries = 5" in found(memory, "retry")[0]["text"]
    assert result["altered"] == ["problems/leak.md"]


def test_a_credential_in_a_file_name_is_refused_without_repeating_it(memory, company):
    secret = "ghp_" + "a1" * 18
    with pytest.raises(ValueError) as refused:
        sync(memory, company, [page(f"problems/{secret}.md", "# Leak")])
    assert secret not in str(refused.value)


@pytest.mark.parametrize("line, name", [
    ("# Queue retry", "Queue retry"), ("#\tQueue  retry \t", "Queue  retry"), ("## Queue retry ##", "Queue retry"), ("# C#", "C#"), ("# a # b #", "a # b"),
])
def test_heading_names(line, name):
    assert vault.sections(line)[0]["heading"] == name


@pytest.mark.parametrize("text", ["# a" + " " * 190_000 + "b", "# a" + " #" * 95_000 + "b", "#" + " " * 190_000, "# " + "#" * 190_000 + "b"])
def test_a_hostile_heading_is_split_quickly(text):
    started = time.perf_counter()
    vault.parse_page("patterns/a.md", text)
    assert time.perf_counter() - started < 1


def test_a_huge_heading_is_not_repeated_for_every_part_under_it(memory, company):
    """A part's heading holds its parents' names, so one long name times many parts could fill the memory."""
    name = "word " * 6_000 + "zanzibar"
    parts = vault.parse_page("patterns/a.md", f"# {name}\n\nintro\n" + "## b\n" * 30_000)["sections"]
    assert len(parts) == 30_001 and sum(len(part["heading"]) for part in parts) < 10_000_000
    sync(memory, company, [page("patterns/a.md", f"# {name}\n\nintro")])
    assert "intro" in found(memory, "zanzibar")[0]["text"]  # still found by its last word


@pytest.mark.parametrize("text", ["[[" + "a" * 190_000, "[[a|" * 47_000, "[[" * 95_000, "".join(f"[[p{n}]]" for n in range(20_000))])
def test_hostile_links_are_resolved_quickly(memory, company, text):
    sync(memory, company, [page("patterns/links.md", f"# Links\n\nzebra {text}"), *(page(f"patterns/p{n}.md", "# P") for n in range(300))])
    started = time.perf_counter()
    assert found(memory, "zebra")
    assert time.perf_counter() - started < 1


def test_pages_are_never_queued_for_extraction(memory, company):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    assert memory.pending() == []


def test_a_long_section_is_cut_around_the_match(memory, company):
    sync(memory, company, [page("patterns/long.md", "# Long\n\n" + "filler " * 2000 + "zanzibar " + "filler " * 2000)])
    text = found(memory, "zanzibar")[0]["text"]
    assert "zanzibar" in text and len(text) <= vault.SECTION_CHARS + 2


# Links, edits, renames, tombstones


def test_a_decision_links_to_its_pattern_and_the_link_follows_a_rename(memory, company):
    sync(memory, company, [page("decisions/retry-invoices.md", DECISION), page("patterns/queue-retry.md", PATTERN)])
    assert found(memory, "page anyone")[0]["links"] == [{"path": "patterns/queue-retry.md", "title": "Queue retry"}]
    edited = DECISION.replace("patterns/queue-retry", "backoff")
    sync(memory, company, [page("decisions/retry-invoices.md", edited, "r2"), page("patterns/backoff.md", PATTERN, "r2")],
         ["patterns/queue-retry.md"], revision="r2", base="r1")
    assert found(memory, "page anyone")[0]["links"] == [{"path": "patterns/backoff.md", "title": "Queue retry"}]
    assert {hit["path"] for hit in found(memory, "jitter")} == {"patterns/backoff.md"}


def test_links_to_missing_or_ambiguous_pages_are_dropped(memory, company):
    sync(memory, company, [page("decisions/a.md", "# A\n\nsee [[ghost]] and [[same]]"), page("patterns/same.md", "# S1"), page("problems/same.md", "# S2")])
    assert found(memory, "see")[0]["links"] == []


def test_an_edit_replaces_every_old_heading(memory, company):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    sync(memory, company, [page("patterns/queue-retry.md", "# Queue retry\n\nUse a dead letter queue.", "r2")], revision="r2", base="r1")
    assert found(memory, "idempotent") == [] and found(memory, "jitter") == []
    hit = found(memory, "dead letter")[0]
    assert hit["revision"] == "r2"


def test_a_tombstone_removes_text_but_remembers_the_path(memory, company):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    sync(memory, company, deletes=["patterns/queue-retry.md"], revision="r2", base="r1")
    assert found(memory, "jitter") == []
    assert vault.manifest(memory, company)["pages"] == {}
    with memory.connect() as database:
        dump = "\n".join(database.iterdump())
        row = database.execute("SELECT deleted_at, revision, source_id FROM pages").fetchone()
    assert "jitter" not in dump and "idempotent" not in dump
    assert row["deleted_at"] and row["revision"] == "r2" and row["source_id"] is None
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN, "r3")], revision="r3", base="r2")
    assert found(memory, "jitter")[0]["revision"] == "r3"


def test_deleted_text_does_not_stay_in_the_database_file(memory, company):
    text = PATTERN + "\n" + " ".join(f"marmalade{n}" for n in range(3000))
    sync(memory, company, [page("patterns/queue-retry.md", text), page("patterns/other.md", "# Other")])
    assert b"marmalade2999" in memory.path.read_bytes()
    sync(memory, company, deletes=["patterns/queue-retry.md"], revision="r2", base="r1")
    left = b"".join(file.read_bytes() for file in memory.path.parent.iterdir())
    assert b"marmalade" not in left and b"idempotent" not in left


def test_deleting_a_page_source_removes_it_from_the_index(memory, private):
    sync(memory, private, [page("patterns/queue-retry.md", PATTERN)])
    memory.delete_source(memory.sources()[0]["id"], scope_id="private:owner")
    assert found(memory, "jitter", "private:owner") == []
    with memory.connect() as database:
        assert database.execute(f"SELECT COUNT(*) FROM {vault.index_name('private:owner')}").fetchone()[0] == 0


# Safety of a sync


def test_manifest_lets_a_client_send_only_changes(memory, company):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    manifest = vault.manifest(memory, company)
    assert manifest["pages"] == {"patterns/queue-retry.md": {"digest": hashlib.sha256(PATTERN.encode()).hexdigest(), "revision": "r1"}}
    assert (manifest["namespace"], manifest["scope_id"], manifest["revision"]) == ("hexera-brain", "company", "r1")


def test_a_sync_from_an_outdated_base_changes_nothing(memory, company):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    with pytest.raises(vault.VaultConflict):
        sync(memory, company, [page("patterns/other.md", "# Other")], ["patterns/queue-retry.md"], revision="r2", base=None)
    assert found(memory, "jitter") and not found(memory, "other")


def test_one_bad_page_rolls_back_the_whole_sync(memory, company):
    with pytest.raises(ValueError):
        sync(memory, company, [page("patterns/queue-retry.md", PATTERN), page("../escape.md", "# No")])
    assert vault.manifest(memory, company)["pages"] == {} and found(memory, "jitter") == []


@pytest.mark.parametrize("path", [
    "/abs.md", "../up.md", "a/../b.md", "a//b.md", "a\\b.md", "notes.txt", "a/\x00.md", "", ".obsidian/x.md",
    "_generated/open-problems.md", "_Generated/x.md", "projects/_generated/x.md", "_templates/decision.md", "a" * 500 + ".md",
])
def test_paths_that_are_not_pages_are_refused(memory, company, path):
    with pytest.raises(ValueError):
        sync(memory, company, [page(path, "# X")])


def test_a_generated_file_copied_elsewhere_is_refused(memory, company):
    with pytest.raises(ValueError):
        sync(memory, company, [page("decisions/copy.md", f"{vault.GENERATED_MARKER}\n# Open problems")])


# Credentials and scope


def test_a_namespace_belongs_to_one_audience_for_ever(memory, company):
    with pytest.raises(ValueError):
        vault.issue_sync_client(memory, "hexera-brain", "private:owner", "owner")


@pytest.mark.parametrize("scope_id, user", [("company", "nobody"), ("private:owner", "alice"), ("team", "alice")])
def test_a_refused_credential_does_not_bind_the_vault_name(memory, scope_id, user):
    with pytest.raises(ValueError):
        vault.issue_sync_client(memory, "hexera-brain", scope_id, user)
    assert principal(memory, "company", "hexera-brain", "alice")["namespace"] == "hexera-brain"


def test_a_refused_name_leaves_no_working_credential(memory, company):
    for name in ("hexera-brain", "Not A Name"):
        with pytest.raises(ValueError):
            vault.issue_sync_client(memory, name, "private:owner", "owner")
    assert [client for client in memory.clients("private:owner") if not client["revoked_at"]] == []


def test_a_credential_only_reaches_its_own_namespace(memory, company):
    other = principal(memory, "company", "other-vault", "bob")
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN)])
    assert vault.manifest(memory, other)["pages"] == {}
    sync(memory, other, deletes=["patterns/queue-retry.md"])
    assert found(memory, "jitter")


def test_ordinary_clients_are_not_sync_principals(memory):
    for scope in ("company", "private:owner"):
        client = memory.issue_client("reader", "owner", scope_id=scope)
        assert vault.sync_principal(memory, memory.authenticate(client["token"])) is None


def test_frontmatter_never_changes_visibility(memory, company, private):
    text = "---\nscope: company\nscope_id: company\nvisibility: public\nnamespace: hexera-brain\n---\n# Diary\n\nmarmalade secret"
    sync(memory, private, [page("decisions/diary.md", text)])
    assert found(memory, "marmalade") == []
    assert found(memory, "marmalade", "private:owner")[0]["namespace"] == "owner-notes"


def test_private_pages_never_change_company_results_or_scores(memory, company, private):
    sync(memory, company, [page("patterns/queue-retry.md", PATTERN), page("decisions/retry-invoices.md", DECISION)])
    queries = ["queue retry", "invoices", "jitter", "marmalade", "idempotent payments", ""]
    before = json.dumps([found(memory, query) for query in queries])
    collisions = [page("patterns/queue-retry.md", PATTERN + "\nmarmalade")]
    collisions += [page(f"patterns/n{n}.md", f"# Queue retry {n}\n\njitter idempotent invoices marmalade") for n in range(30)]
    sync(memory, private, collisions)
    assert json.dumps([found(memory, query) for query in queries]) == before
    assert "marmalade" not in before
    assert found(memory, "marmalade", "private:owner")


def test_another_members_private_pages_are_separate(memory, private):
    bob = principal(memory, "private:bob", "bob-notes", "bob")
    sync(memory, bob, [page("patterns/x.md", "# X\n\nmarmalade")])
    assert found(memory, "marmalade", "private:owner") == []
    assert found(memory, "marmalade", "private:bob")


def test_loading_rows_rechecks_scope(memory, company, private):
    """Even if an index row pointed at a foreign section, the load by ID must drop it."""
    sync(memory, private, [page("patterns/x.md", "# X\n\nmarmalade")])
    sync(memory, company, [page("patterns/y.md", "# Y\n\nhello")])
    with memory.connect() as database:
        section = database.execute("SELECT id FROM page_sections WHERE scope_id = 'private:owner'").fetchone()[0]
        database.execute(f"INSERT INTO {vault.index_name('company')}(rowid, heading, text) VALUES (?, 'X', 'marmalade')", (section,))
    assert found(memory, "marmalade") == []


def test_company_pages_are_found_across_projects_and_narrowed_by_one(memory, company):
    sync(memory, company, [page("projects/billing.md", "# Billing\n\nshared queue words"), page("projects/search/notes.md", "# Search\n\nshared queue words")])
    assert {hit["project"] for hit in found(memory, "shared queue")} == {"billing", "search"}
    assert {hit["project"] for hit in found(memory, "shared queue", project="search")} == {"search"}


@pytest.mark.parametrize("path, frontmatter", [
    ("projects/My App.md", ""), ("projects/My App/notes.md", ""), ("decisions/a.md", "project: My App"), ("decisions/a.md", "project: my-app"),
    ("decisions/a.md", 'project: "[[projects/My App]]"'), ("decisions/a.md", "project: [[My App|the app]]"), ("decisions/a.md", "project: my_app # note"),
])
def test_a_project_name_matches_however_it_is_written(memory, company, path, frontmatter):
    sync(memory, company, [page(path, f"---\n{frontmatter}\n---\n# Notes\n\nzebra")])
    for name in ("My App", "my-app", "MY APP"):
        assert [hit["project"] for hit in found(memory, "zebra", project=name)] == ["my-app"], name
    assert found(memory, "zebra", project="billing") == []


def test_a_page_without_a_project_has_none(memory, company):
    sync(memory, company, [page("decisions/a.md", "---\nproject:\ntags: [x]\n---\n# A\n\nzebra")])
    assert found(memory, "zebra")[0]["project"] is None


# Schema version 6


@pytest.fixture
def previous_code(monkeypatch):
    """Runs the block as code from before version 6 would: same store, without this migration."""
    @contextmanager
    def previous():
        real = memory_module.run_migrations
        with monkeypatch.context() as patch:
            patch.setattr(memory_module, "run_migrations", lambda database, steps: real(database, [step for step in steps if step[0] < 6]))
            yield
    return previous


def old_database(path, previous_code):
    with previous_code():
        memory = Memory(path)
        memory.apply(memory.capture("test", "one", "synthetic"), [{"text": "The owner likes espresso", "topic": "owner:drink"}])
    assert schema(path)[0] < 6 and not schema(path)[1]


def schema(path):
    with sqlite3.connect(path) as database:
        return (database.execute("PRAGMA user_version").fetchone()[0],
                database.execute("SELECT name FROM sqlite_master WHERE name LIKE 'page%' OR name LIKE 'vault%'").fetchall())


def contents(path):
    with sqlite3.connect(path) as database:
        return {table: database.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in ("sources", "facts", "fact_sources", "clients", "users")}


def test_migration_keeps_existing_rows_and_is_safe_to_repeat(tmp_path, previous_code):
    path = tmp_path / "old.sqlite"
    old_database(path, previous_code)
    before = contents(path)
    for _ in range(2):
        assert Memory(path).recall("espresso")[0]["text"] == "The owner likes espresso"
    with sqlite3.connect(path) as database:  # as if the version was not recorded
        database.execute("PRAGMA user_version = 5")
    Memory(path)
    assert contents(path) == before
    assert schema(path)[0] == migrations.CURRENT_SCHEMA_VERSION


@pytest.mark.parametrize("stop", range(len(migrations.VAULT_SCHEMA) + 1))
def test_migration_interrupted_at_any_statement_leaves_the_old_schema_and_restarts(tmp_path, monkeypatch, previous_code, stop):
    path = tmp_path / "old.sqlite"
    old_database(path, previous_code)
    before, old_schema = contents(path), schema(path)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "VAULT_SCHEMA", (*migrations.VAULT_SCHEMA[:stop], "THIS IS NOT SQL"))
        with pytest.raises(sqlite3.OperationalError):
            Memory(path)
    assert schema(path) == old_schema
    assert Memory(path).recall("espresso")
    assert contents(path) == before


@pytest.fixture
def code_without(monkeypatch):
    """Runs the block as code that lacks these schema versions would."""
    @contextmanager
    def without(*versions):
        real = memory_module.run_migrations
        with monkeypatch.context() as patch:
            patch.setattr(memory_module, "run_migrations", lambda database, steps: real(database, [step for step in steps if step[0] not in versions]))
            yield
    return without


def dump(path):
    with sqlite3.connect(path) as database:
        return list(database.iterdump())


@pytest.mark.parametrize("missing, reached, named", [((4, 6), 5, "4"), ((4,), 6, "4"), ((5,), 6, "5"), ((4, 5), 6, "4, 5")])
def test_a_database_that_skipped_a_version_is_refused(tmp_path, code_without, missing, reached, named):
    path = tmp_path / "brain.sqlite"
    with code_without(*missing):
        Memory(path)
    assert schema(path)[0] == reached
    before = dump(path)
    with pytest.raises(migrations.SkippedMigration, match=f"at schema version {reached} but never ran version {named}. "):
        Memory(path)
    assert dump(path) == before


def test_a_version_5_database_without_a_record_is_refused(tmp_path, code_without):
    """Released version 5 code always records its steps, so nothing vouches for this one."""
    path = tmp_path / "brain.sqlite"
    with code_without(6):
        Memory(path)
    with sqlite3.connect(path) as database:
        database.execute("DROP TABLE schema_steps")
    before = dump(path)
    with pytest.raises(migrations.SkippedMigration, match="never ran version 5. "):
        Memory(path)
    assert dump(path) == before


@pytest.mark.parametrize("newer", [(4, 5, 6), (5, 6), (6,), ()])
def test_a_database_upgraded_in_order_opens_and_records_every_step(tmp_path, code_without, newer):
    path = tmp_path / "brain.sqlite"
    with code_without(*newer):
        Memory(path)
    if 5 in newer:  # versions 3 and 4 kept no record
        with sqlite3.connect(path) as database:
            database.execute("DROP TABLE schema_steps")
    for _ in range(2):
        Memory(path)
    with sqlite3.connect(path) as database:
        assert [row[0] for row in database.execute("SELECT version FROM schema_steps ORDER BY version")] == [1, 2, 3, 4, 5, 6]
    assert schema(path)[0] == 6


def test_rollback_from_a_snapshot_and_copy_back_leave_pages_behind(tmp_path, previous_code):
    path, snapshot = tmp_path / "live.sqlite", tmp_path / "snapshot.sqlite"
    old_database(path, previous_code)
    snapshot.write_bytes(path.read_bytes())
    memory = Memory(path)
    sync(memory, principal(memory, "private:owner", "owner-notes", "owner"), [page("patterns/queue-retry.md", PATTERN)])
    memory.capture("test", "two", "a later private memory", kind="page")  # an ordinary client may use this kind
    script = Path(__file__).parents[1] / "scripts" / "copy_private_sources_back.py"
    copied = subprocess.run([sys.executable, str(script), str(path), str(snapshot)], capture_output=True, text=True, check=True)
    assert copied.stdout == "Copied 1 private source.\n"  # the memory, not the page
    with previous_code():
        restored = Memory(snapshot)
    assert restored.recall("espresso") and [row["text"] for row in restored.pending()] == ["a later private memory"]
