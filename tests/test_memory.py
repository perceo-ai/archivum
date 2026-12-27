import sqlite3
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from archivum_v2 import backup
from archivum_v2.migrations import CURRENT_SCHEMA_VERSION, UnsupportedSchemaVersion
from archivum_v2.memory import Memory, SourceConflict


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "memory.sqlite")


def test_capture_idempotence_and_conflict(memory):
    source = memory.capture("claude", "machine/session/0", "First conversation")
    assert memory.capture("claude", "machine/session/0", "First conversation") == source
    with pytest.raises(SourceConflict):
        memory.capture("claude", "machine/session/0", "Different conversation")
    assert len(memory.pending()) == 1
    assert memory.capture("claude", "machine/session/1", "Next conversation") != source


def test_sources_are_idempotent_within_scope_not_across_scopes(memory):
    private = memory.capture("codex", "session/1", "Private note")
    company = memory.capture("codex", "session/1", "Company note", scope_id="company")
    assert company != private
    assert memory.capture("codex", "session/1", "Company note", scope_id="company") == company
    with pytest.raises(SourceConflict):
        memory.capture("codex", "session/1", "Changed company note", scope_id="company")


def test_recall_candidates_and_corrections_stay_in_scope(memory):
    private = memory.capture("manual", "private", "Private queue retry")
    memory.apply(private, [{"text": "Private retry setting is three attempts", "topic": "project:private:retry"}])
    company = memory.capture("manual", "company", "Company queue retry", scope_id="company")
    memory.apply(company, [{"text": "Company retry setting is five attempts", "topic": "project:company:retry"}], scope_id="company")

    assert [fact["text"] for fact in memory.recall("retry")] == ["Private retry setting is three attempts"]
    assert [fact["text"] for fact in memory.recall("retry", scope_id="company")] == ["Company retry setting is five attempts"]
    assert [fact["text"] for fact in memory.recall("", scope_id="company")] == ["Company retry setting is five attempts"]
    assert [fact["text"] for fact in memory.candidates("retry setting", scope_id="company")] == ["Company retry setting is five attempts"]

    private_id = memory.recall("retry")[0]["id"]
    with pytest.raises(ValueError):
        memory.correct(private_id, "Company should not correct private data", scope_id="company")


def test_company_projects_keep_authorship_and_project_boundaries(memory):
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    project_a = memory.upsert_project("project-a", "Project A")["id"]
    project_b = memory.upsert_project("project-b", "Project B")["id"]
    memory.map_repo("github.com/hexera/project-a", "project-a")

    a_source = memory.capture(
        "codex",
        "company/a",
        "Shared retry setting",
        scope_id="company",
        author_id="alice",
        project_id=project_a,
        client_id="alice-client",
        branch="main",
        session_id="session-a",
    )
    b_source = memory.capture(
        "codex",
        "company/b",
        "Shared retry setting",
        scope_id="company",
        author_id="bob",
        project_id=project_b,
        client_id="bob-client",
        branch="feature/retry",
        session_id="session-b",
    )
    memory.apply(a_source, [{"text": "Retry timeout is 30 seconds", "topic": "project:retry:setting"}], scope_id="company")
    memory.apply(b_source, [{"text": "Retry timeout is 30 seconds", "topic": "project:retry:setting"}], scope_id="company")

    assert memory.repo_mapping("github.com/hexera/project-a")["project_id"] == project_a
    assert memory.source(a_source, scope_id="company")["author_id"] == "alice"
    all_results = memory.recall("retry timeout", scope_id="company")
    assert len(all_results) == 2
    assert {fact["project_id"] for fact in all_results} == {project_a, project_b}
    assert {fact["author_id"] for fact in all_results} == {"alice", "bob"}
    assert [fact["project_id"] for fact in memory.recall("retry timeout", scope_id="company", project_id=project_a)] == [project_a]
    assert [fact["project_id"] for fact in memory.recall("retry timeout", scope_id="company", project_id=project_b)] == [project_b]


def test_supersession_does_not_cross_project_boundaries(memory):
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    project_a = memory.upsert_project("project-a", "Project A")["id"]
    project_b = memory.upsert_project("project-b", "Project B")["id"]
    a_source = memory.capture("manual", "a", "A setting", scope_id="company", author_id="alice", project_id=project_a)
    memory.apply(a_source, [{"text": "Retry limit is 3", "topic": "project:retry:limit", "occurred_at": "2026-01-01"}], scope_id="company")
    a_fact = memory.recall("retry", scope_id="company", project_id=project_a)[0]
    b_source = memory.capture("manual", "b", "B setting", scope_id="company", author_id="bob", project_id=project_b)
    memory.apply(
        b_source,
        [{"text": "Retry limit is 9", "topic": "project:retry:limit", "occurred_at": "2026-02-01", "supersedes": a_fact["id"]}],
        scope_id="company",
    )

    assert [fact["text"] for fact in memory.recall("retry", scope_id="company", project_id=project_a)] == ["Retry limit is 3"]
    assert [fact["text"] for fact in memory.recall("retry", scope_id="company", project_id=project_b)] == ["Retry limit is 9"]


def test_owner_topics_are_normalized_to_the_authenticated_author(memory):
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    alice = memory.capture("manual", "alice", "Alice editor", scope_id="company", author_id="alice")
    memory.apply(alice, [{"text": "Alice prefers vim", "topic": "owner:editor", "occurred_at": "2026-01-01"}], scope_id="company")
    alice_fact = memory.recall("vim", scope_id="company")[0]
    bob = memory.capture("manual", "bob", "Bob editor", scope_id="company", author_id="bob")
    memory.apply(
        bob,
        [{"text": "Bob prefers emacs", "topic": "owner:editor", "occurred_at": "2026-02-01", "supersedes": alice_fact["id"]}],
        scope_id="company",
    )

    results = memory.recall("prefers", scope_id="company")
    assert {fact["text"] for fact in results} == {"Alice prefers vim", "Bob prefers emacs"}
    assert {fact["topic"] for fact in results} == {"person:alice:editor", "person:bob:editor"}


def test_identical_personal_claims_do_not_dedup_across_authors(memory):
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    alice = memory.capture("manual", "alice-same", "Alice editor", scope_id="company", author_id="alice")
    bob = memory.capture("manual", "bob-same", "Bob editor", scope_id="company", author_id="bob")

    memory.apply(alice, [{"text": "I prefer vim", "topic": "owner:editor"}], scope_id="company")
    memory.apply(bob, [{"text": "I prefer vim", "topic": "owner:editor"}], scope_id="company")

    results = memory.recall("vim", scope_id="company")
    assert len(results) == 2
    assert {fact["author_id"] for fact in results} == {"alice", "bob"}
    assert {fact["topic"] for fact in results} == {"person:alice:editor", "person:bob:editor"}


def test_claim_about_the_author_is_filed_under_the_author(memory):
    memory.upsert_user("alice", "Alice", workspace_role="member")
    memory.upsert_user("bob", "Bob", workspace_role="member")
    bob = memory.capture("manual", "bob-forged", "Bob editor", scope_id="company", author_id="bob")

    memory.apply(bob, [{"text": "I prefer emacs", "topic": "person:alice:editor", "subject": "author"}], scope_id="company")

    fact = memory.recall("emacs", scope_id="company")[0]
    assert fact["author_id"] == "bob"
    assert fact["topic"] == "person:bob:editor"


def test_private_duplicate_detection_ignores_extracted_topic(memory):
    first = memory.capture("manual", "private-one", "same statement")
    second = memory.capture("manual", "private-two", "same statement again")
    third = memory.capture("manual", "private-three", "same statement final")

    memory.apply(first, [{"text": "The owner keeps one duplicate", "topic": "owner:first"}])
    memory.apply(second, [{"text": "The owner keeps one duplicate", "topic": "project:other:first"}])
    memory.apply(third, [{"text": "The owner keeps one duplicate", "topic": None}])

    results = memory.recall("duplicate")
    assert len(results) == 1
    assert results[0]["text"] == "The owner keeps one duplicate"


def test_private_newer_same_text_replaces_across_topics(memory):
    first = memory.capture("manual", "private-old", "old statement")
    second = memory.capture("manual", "private-new", "new statement")

    memory.apply(first, [{"text": "The owner uses vim", "topic": "owner:editor", "occurred_at": "2026-01-01"}])
    memory.apply(second, [{"text": "The owner uses vim", "topic": "project:tools:editor", "occurred_at": "2026-02-01"}])

    results = memory.recall("vim")
    assert len(results) == 1
    assert results[0]["topic"] == "project:tools:editor"


def test_disabled_users_cannot_authenticate_clients(memory):
    memory.upsert_user("bob", "Bob", workspace_role="member")
    client = memory.issue_client("bob laptop", "agent", scope_id="private:bob", user_id="bob")
    assert memory.authenticate(client["token"]) is not None
    memory.upsert_user("bob", "Bob", state="disabled", workspace_role="member")
    assert memory.authenticate(client["token"]) is None


def test_owner_user_cannot_be_disabled(memory):
    with pytest.raises(ValueError, match="owner cannot be disabled"):
        memory.upsert_user("owner", "Owner", state="disabled", workspace_role="admin")
    assert memory.users()[0]["state"] == "active"


def test_private_clients_must_match_their_user_scope(memory):
    memory.upsert_user("bob", "Bob", workspace_role="member")

    with pytest.raises(ValueError, match="private client scope must match user"):
        memory.issue_client("bob wrong private", "agent", scope_id="private:owner", user_id="bob")
    with pytest.raises(ValueError, match="permitted audiences must match"):
        memory.issue_client("bob broad", "agent", scope_id="private:bob", user_id="bob", permitted_audiences=["private:bob", "company"])

    client = memory.issue_client("bob private", "agent", scope_id="private:bob", user_id="bob")
    assert memory.authenticate(client["token"])["scope_id"] == "private:bob"


def test_private_entity_redirect_does_not_rewrite_company_topics(memory):
    private = memory.capture("manual", "private", "Private old project")
    memory.apply(private, [{"text": "Private old project fact", "topic": "project:old:name"}])
    memory.merge_entity("project:old", "project:new")
    company = memory.capture("manual", "company", "Company old project", scope_id="company")
    memory.apply(company, [{"text": "Company old project fact", "topic": "project:old:name"}], scope_id="company")

    assert memory.recall("company", entity="project:old", scope_id="company")[0]["topic"] == "project:old:name"
    assert memory.recall("company", entity="project:new", scope_id="company") == []


def test_private_entity_merge_does_not_rewrite_existing_company_topics(memory):
    private = memory.capture("manual", "private", "Private old project")
    memory.apply(private, [{"text": "Private old project fact", "topic": "project:old:name"}])
    company = memory.capture("manual", "company", "Company old project", scope_id="company")
    memory.apply(company, [{"text": "Company old project fact", "topic": "project:old:name"}], scope_id="company")

    memory.merge_entity("project:old", "project:new")

    assert memory.recall("private", entity="project:new")[0]["topic"] == "project:new:name"
    assert memory.recall("company", entity="project:old", scope_id="company")[0]["topic"] == "project:old:name"
    assert memory.recall("company", entity="project:new", scope_id="company") == []


def test_api_sources_redact_known_secret_shapes_before_storage(memory):
    secret = "ghp_" + "a" * 30
    memory.capture("manual", "secret-test", f"Here is my token: {secret}")
    assert secret not in memory.sources()[0]["text"]
    assert "REDACTED" in memory.sources()[0]["text"]


def test_facts_persist_with_provenance_and_current_recall(memory, tmp_path):
    source = memory.capture("codex", "s/0", "I moved to Seattle.")
    memory.apply(source, [{"text": "The owner moved to Seattle", "occurred_at": "2026-01-01"}])
    restarted = Memory(tmp_path / "memory.sqlite")
    fact = restarted.recall("Seattle")[0]
    assert fact["source_id"] == source
    assert fact["occurred_at"] == "2026-01-01"
    assert fact["recorded_at"]
    assert restarted.recall("unrelated") == []
    assert restarted.pending() == []


def test_legacy_unscoped_database_is_stamped_private_and_releases_source_uniqueness(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as database:
        database.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            );
            CREATE TABLE facts (
                id TEXT PRIMARY KEY, text TEXT NOT NULL, occurred_at TEXT,
                recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT
            );
            CREATE TABLE fact_sources (
                fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                PRIMARY KEY (fact_id, source_id)
            );
            CREATE TABLE clients (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT
            );
            INSERT INTO sources VALUES ('s1', 'codex', 'session/1', 'legacy text', 'digest', '2026-01-01', 'done', NULL, 0, 0, NULL);
            INSERT INTO facts VALUES ('f1', 'Legacy private phrase', NULL, '2026-01-01', 's1', NULL, NULL);
            INSERT INTO fact_sources VALUES ('f1', 's1');
        """)

    migrated = Memory(path)
    with sqlite3.connect(path) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
    assert [fact["text"] for fact in migrated.recall("legacy")] == ["Legacy private phrase"]
    company = migrated.capture("codex", "session/1", "Company text", scope_id="company")
    migrated.apply(company, [{"text": "Company phrase"}], scope_id="company")
    assert migrated.recall("company") == []
    assert [fact["text"] for fact in migrated.recall("company", scope_id="company")] == ["Company phrase"]


def test_legacy_migration_links_clients_and_clears_reviewed_state(tmp_path):
    path = tmp_path / "legacy-review.sqlite"
    with sqlite3.connect(path) as database:
        database.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            );
            CREATE TABLE facts (
                id TEXT PRIMARY KEY, text TEXT NOT NULL, occurred_at TEXT,
                recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT
            );
            CREATE TABLE fact_sources (
                fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                PRIMARY KEY (fact_id, source_id)
            );
            CREATE TABLE clients (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT
            );
            CREATE TABLE entities (
                key TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
                summary TEXT, summary_fact_ids TEXT, summarized_at TEXT,
                dirty INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 3, retry_at TEXT
            );
            CREATE TABLE fact_vectors (fact_id TEXT PRIMARY KEY, model TEXT NOT NULL, vector BLOB NOT NULL);
            CREATE TABLE oauth_tokens (
                token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL,
                subject TEXT NOT NULL, expires_at REAL NOT NULL
            );
            INSERT INTO clients VALUES ('client-a', 'old client', 'agent', 'hash', '2026-01-01', NULL);
            INSERT INTO sources VALUES ('s1', 'codex', 'client-a/session-1', 'legacy text', 'digest', '2026-01-01', 'done', NULL, 0, 0, NULL);
            INSERT INTO facts VALUES ('f1', 'Legacy linked phrase', NULL, '2026-01-01', 's1', NULL, 'project:legacy:name');
            INSERT INTO fact_sources VALUES ('f1', 's1');
            INSERT INTO entities VALUES ('project:legacy', 'project', 'legacy', '["legacy"]', 'stale summary', '["f1"]', '2026-01-01', 0, 3, '2026-01-02');
            INSERT INTO fact_vectors VALUES ('f1', 'old-model', x'00000000');
            INSERT INTO oauth_tokens VALUES ('token', 'access', 'oauth-client', 'client-a', 9999999999);
        """)

    migrated = Memory(path)

    assert migrated.source("s1")["client_id"] == "client-a"
    with sqlite3.connect(path) as database:
        entity = database.execute("SELECT summary, summary_fact_ids, summarized_at, dirty, attempts, retry_at FROM entities WHERE key = 'project:legacy'").fetchone()
        assert entity == (None, None, None, 1, 0, None)
        assert database.execute("SELECT COUNT(*) FROM fact_vectors").fetchone()[0] == 0
        assert database.execute("SELECT COUNT(*) FROM oauth_tokens").fetchone()[0] == 0
        assert database.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_schema_version_four_adds_restartable_company_settings(tmp_path):
    path = tmp_path / "settings.sqlite"
    memory = Memory(path)
    memory.set_company_capture_paused(True)
    assert memory.company_capture_paused()

    restarted = Memory(path)

    assert restarted.company_capture_paused()
    with sqlite3.connect(path) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert database.execute("SELECT value FROM company_settings WHERE key = 'capture_paused'").fetchone()[0] == "1"


def test_interrupted_source_rebuild_can_restart_from_leftover_temp_table(tmp_path):
    path = tmp_path / "interrupted.sqlite"
    with sqlite3.connect(path) as database:
        database.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            );
            CREATE TABLE sources_new (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(scope_id, agent, external_id)
            );
            CREATE TABLE facts (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL DEFAULT 'private:owner',
                text TEXT NOT NULL, occurred_at TEXT,
                recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT
            );
            CREATE TABLE fact_sources (
                fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                PRIMARY KEY (fact_id, source_id)
            );
            CREATE TABLE clients (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT,
                scope_id TEXT NOT NULL DEFAULT 'private:owner'
            );
            INSERT INTO sources VALUES ('s1', 'private:owner', 'codex', 'session/1', 'legacy text', 'digest', '2026-01-01', 'done', NULL, 0, 0, NULL);
            INSERT INTO facts VALUES ('f1', 'private:owner', 'Interrupted private phrase', NULL, '2026-01-01', 's1', NULL, NULL);
            INSERT INTO fact_sources VALUES ('f1', 's1');
        """)

    migrated = Memory(path)
    assert [fact["text"] for fact in migrated.recall("interrupted")] == ["Interrupted private phrase"]
    with sqlite3.connect(path) as database:
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "sources_new" not in tables


def test_concurrent_legacy_migration_open_is_serialized(tmp_path):
    path = tmp_path / "legacy-race.sqlite"
    with sqlite3.connect(path) as database:
        database.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            );
            CREATE TABLE facts (
                id TEXT PRIMARY KEY, text TEXT NOT NULL, occurred_at TEXT,
                recorded_at TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
                supersedes TEXT REFERENCES facts(id) ON DELETE SET NULL, topic TEXT
            );
            CREATE TABLE fact_sources (
                fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                PRIMARY KEY (fact_id, source_id)
            );
            CREATE TABLE clients (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT
            );
            INSERT INTO sources VALUES ('s1', 'codex', 'session/1', 'legacy text', 'digest', '2026-01-01', 'done', NULL, 0, 0, NULL);
            INSERT INTO facts VALUES ('f1', 'Concurrent private phrase', NULL, '2026-01-01', 's1', NULL, NULL);
            INSERT INTO fact_sources VALUES ('f1', 's1');
        """)

    code = "import sys; from archivum_v2.memory import Memory; print(Memory(sys.argv[1]).recall('concurrent')[0]['text'])"
    processes = [subprocess.Popen([sys.executable, "-c", code, str(path)], cwd=Path(__file__).parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    results = [process.communicate(timeout=10) + (process.returncode,) for process in processes]

    assert [returncode for _, _, returncode in results] == [0, 0, 0, 0]
    assert [stdout.strip() for stdout, _, _ in results] == ["Concurrent private phrase"] * 4


def test_backup_command_copies_without_migrating_source(tmp_path, monkeypatch):
    source = tmp_path / "legacy.sqlite"
    target = tmp_path / "backup.sqlite"
    with sqlite3.connect(source) as database:
        database.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, external_id TEXT NOT NULL,
                text TEXT NOT NULL, digest TEXT NOT NULL, recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                processed INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT,
                UNIQUE(agent, external_id)
            );
        """)

    monkeypatch.setenv("ARCHIVUM_DB", str(source))
    monkeypatch.setattr(sys, "argv", ["backup", str(target)])
    backup.main()
    with sqlite3.connect(source) as database:
        assert "scope_id" not in {row[1] for row in database.execute("PRAGMA table_info(sources)")}
    with sqlite3.connect(target) as database:
        assert "scope_id" not in {row[1] for row in database.execute("PRAGMA table_info(sources)")}


@pytest.mark.parametrize("name", ["brain#prod.sqlite", "brain?prod.sqlite", "brain%41prod.sqlite"])
def test_backup_command_quotes_database_path_and_verifies_counts(tmp_path, monkeypatch, name):
    source = tmp_path / name
    target = tmp_path / f"{name}.backup"
    with sqlite3.connect(source) as database:
        database.executescript("""
            CREATE TABLE sources (id TEXT PRIMARY KEY, text TEXT NOT NULL);
            CREATE TABLE facts (id TEXT PRIMARY KEY, text TEXT NOT NULL);
            INSERT INTO sources VALUES ('s1', 'source text');
            INSERT INTO facts VALUES ('f1', 'fact text');
        """)

    monkeypatch.setenv("ARCHIVUM_DB", str(source))
    monkeypatch.setattr(sys, "argv", ["backup", str(target)])
    backup.main()

    assert target.stat().st_size > 0
    with sqlite3.connect(source) as original, sqlite3.connect(target) as copied:
        for table in ("sources", "facts"):
            assert copied.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == original.execute(f"SELECT COUNT(*) FROM {table}").fetchone()


def test_keyword_recall_keeps_specific_match_in_large_private_corpus(memory):
    vocabulary = ["server", "build", "deploy", "test", "queue", "worker", "token", "index", "cache", "graph"]
    facts = [
        {
            "text": f"The project is set to use the {vocabulary[index % len(vocabulary)]} for the {vocabulary[(index * 7) % len(vocabulary)]} and it is what the team runs in step {index}",
            "topic": f"project:p{index % 40}:s{index}",
        }
        for index in range(4000)
    ]
    facts.insert(5, {"text": "Caching of thumbnails lives in Redis", "topic": "service:thumbs:store"})
    source = memory.capture("manual", "large-corpus", "seed")
    memory.apply(source, facts)

    assert any("Redis" in fact["text"] for fact in memory.recall("cache thumbnails", 20))


def test_schema_version_is_recorded_and_newer_versions_are_rejected(tmp_path):
    path = tmp_path / "versioned.sqlite"
    Memory(path)
    with sqlite3.connect(path) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        database.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION + 1}")

    with pytest.raises(UnsupportedSchemaVersion):
        Memory(path)


def test_migration_rollback_rehearsal_restores_real_old_code_database(tmp_path):
    old_root = tmp_path / "old-code"
    old_root.mkdir()
    archive = tmp_path / "old.tar"
    if subprocess.run(["git", "rev-parse", "--verify", "3b8eaf3^{commit}"], capture_output=True).returncode:
        subprocess.run(["git", "fetch", "--depth=200", "origin", "main"], check=True)
    subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), "3b8eaf3"], check=True)
    shutil.unpack_archive(str(archive), old_root)

    live_like = tmp_path / "legacy-live.sqlite"
    seed = """
import sys
from archivum_v2.memory import Memory
m = Memory(sys.argv[1])
agent = m.issue_client("agent", "agent")
previous = None
for index in range(40):
    source = m.capture("codex", f"{agent['id']}/session-{index}", f"source text {index}")
    m.apply(source, [{
        "text": f"Rollback setting {index % 5} is value {index}",
        "topic": f"project:rollback{index % 5}:setting",
        "occurred_at": f"2026-01-{index % 28 + 1:02d}",
        "supersedes": previous,
    }])
    previous = m.recall(f"Rollback setting {index % 5}", 1)[0]["id"]
m.correct(previous, "Rollback corrected private phrase")
"""
    env = {"PYTHONPATH": str(old_root), "PATH": os.environ["PATH"]}
    subprocess.run([sys.executable, "-c", seed, str(live_like)], check=True, env=env, cwd=old_root)

    restricted = tmp_path / "restricted-copy"
    restricted.mkdir(mode=0o700)
    rehearsal = restricted / "rehearsal.sqlite"
    snapshot = restricted / "pre-migration.sqlite"
    shutil.copy2(live_like, rehearsal)
    rehearsal.chmod(0o600)
    subprocess.run(
        [sys.executable, "-c", "import sys; from archivum_v2.memory import Memory; Memory(sys.argv[1]).backup(sys.argv[2])", str(rehearsal), str(snapshot)],
        check=True,
        env=env,
        cwd=old_root,
    )
    snapshot.chmod(0o600)

    migrated = Memory(rehearsal)
    company = migrated.capture("codex", "company-session", "company text", scope_id="company")
    migrated.apply(company, [{"text": "Company rollback phrase"}], scope_id="company")
    assert [fact["text"] for fact in migrated.recall("company", scope_id="company")] == ["Company rollback phrase"]
    (restricted / "rehearsal.sqlite-journal").write_bytes(b"stale journal")

    backup.restore_backup(snapshot, rehearsal)
    assert not (restricted / "rehearsal.sqlite-journal").exists()
    verify = "import sys; from archivum_v2.memory import Memory; m = Memory(sys.argv[1]); print(any('Rollback corrected private phrase' in f['text'] for f in m.recall('corrected', 100)))"
    result = subprocess.run([sys.executable, "-c", verify, str(rehearsal)], check=True, capture_output=True, text=True, env=env, cwd=old_root)
    assert result.stdout.strip() == "True"
    with sqlite3.connect(rehearsal) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "scope_id" not in {row[1] for row in database.execute("PRAGMA table_info(sources)")}


def write_restore_fixture(path, text):
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE sources (id TEXT PRIMARY KEY, text TEXT NOT NULL)")
        database.execute("INSERT INTO sources VALUES ('s1', ?)", (text,))


@pytest.mark.parametrize("backup_name,content", [
    ("missing.sqlite", None),
    ("empty.sqlite", b""),
    ("not-archivum.sqlite", "invalid-schema"),
])
def test_restore_backup_validates_snapshot_before_touching_target(tmp_path, backup_name, content):
    target = tmp_path / "brain.sqlite"
    write_restore_fixture(target, "target survives")
    before = target.read_bytes()
    snapshot = tmp_path / backup_name
    if content == b"":
        snapshot.write_bytes(content)
    elif content == "invalid-schema":
        with sqlite3.connect(snapshot) as database:
            database.execute("CREATE TABLE unrelated (id TEXT)")

    with pytest.raises(ValueError):
        backup.restore_backup(snapshot, target)

    assert target.read_bytes() == before
    with sqlite3.connect(target) as database:
        assert database.execute("SELECT text FROM sources").fetchone()[0] == "target survives"


def test_restore_backup_refuses_to_restore_a_file_over_itself(tmp_path):
    target = tmp_path / "brain.sqlite"
    write_restore_fixture(target, "target survives")
    before = target.read_bytes()

    with pytest.raises(ValueError):
        backup.restore_backup(target, target)

    assert target.read_bytes() == before


def test_restore_backup_moves_current_database_and_sidecars_aside(tmp_path, capsys):
    target = tmp_path / "brain.sqlite"
    snapshot = tmp_path / "snapshot.sqlite"
    write_restore_fixture(target, "old target")
    write_restore_fixture(snapshot, "restored snapshot")
    sidecar = tmp_path / "brain.sqlite-journal"
    sidecar.write_bytes(b"sidecar bytes")

    backup.restore_backup(snapshot, target)
    output = capsys.readouterr().out

    with sqlite3.connect(target) as database:
        assert database.execute("SELECT text FROM sources").fetchone()[0] == "restored snapshot"
    assert not sidecar.exists()
    aside_line = next(line for line in output.splitlines() if "Set aside existing database at " in line)
    aside = Path(aside_line.split(" at ", 1)[1])
    assert aside.is_dir()
    assert (aside / "brain.sqlite").is_file()
    assert (aside / "brain.sqlite-journal").read_bytes() == b"sidecar bytes"


def test_supersession_requires_newer_event_and_keeps_history(memory):
    old_source = memory.capture("claude", "s/0", "Moved to Seattle")
    memory.apply(old_source, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2025-01-01"}])
    old = memory.recall("Seattle")[0]
    new_source = memory.capture("claude", "s/1", "Moved to Portland")
    memory.apply(new_source, [{"text": "Lives in Portland", "topic": "owner:residence", "occurred_at": "2026-01-01", "supersedes": old["id"]}])
    assert memory.recall("Seattle") == []
    assert memory.recall("Portland")[0]["supersedes"] == old["id"]
    assert len(memory.history()) == 2
    stale_source = memory.capture("claude", "s/2", "Previously lived in Boston")
    current = memory.recall("Portland")[0]
    memory.apply(stale_source, [{"text": "Lived in Boston", "topic": "owner:residence", "occurred_at": "2024-01-01", "supersedes": current["id"]}])
    assert memory.recall("Portland")
    assert memory.recall("Boston")[0]["supersedes"] is None


def test_unrelated_topic_cannot_supersede_current_fact(memory):
    source = memory.capture("claude", "a", "I live in Seattle")
    memory.apply(source, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2025-01-01"}])
    current = memory.recall("Seattle")[0]
    other = memory.capture("claude", "b", "I like coffee")
    memory.apply(other, [{"text": "Likes coffee", "topic": "owner:drink", "occurred_at": "2026-01-01", "supersedes": current["id"]}])
    assert memory.recall("Seattle")
    assert memory.recall("coffee")[0]["supersedes"] is None


def test_invalid_batch_is_atomic_and_retryable(memory):
    source = memory.capture("codex", "s/0", "Some text")
    with pytest.raises(ValueError):
        memory.apply(source, [{"text": "Valid fact"}, {"text": "", "occurred_at": "bad"}])
    assert memory.history() == []
    assert memory.pending()[0]["id"] == source


def test_owner_correction_preserves_history(memory):
    source = memory.capture("manual", "s/0", "The owner likes tea")
    memory.apply(source, [{"text": "The owner likes tea"}])
    original = memory.recall("tea")[0]
    replacement = memory.correct(original["id"], "The owner likes coffee")
    assert memory.recall("tea") == []
    assert memory.recall("coffee")[0]["id"] == replacement
    assert len(memory.history()) == 2


def test_delete_source_removes_derived_facts_and_reactivates_predecessor(memory):
    source = memory.capture("claude", "s/0", "I live in Seattle")
    memory.apply(source, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2025-01-01"}])
    original = memory.recall("Seattle")[0]
    later = memory.capture("claude", "s/1", "I live in Portland")
    memory.apply(later, [{"text": "Lives in Portland", "topic": "owner:residence", "occurred_at": "2026-01-01", "supersedes": original["id"]}])
    memory.delete_source(later)
    assert memory.recall("Seattle")
    assert memory.recall("Portland") == []


def test_duplicate_fact_keeps_other_source_when_one_source_is_deleted(memory):
    first = memory.capture("claude", "a", "I like coffee")
    second = memory.capture("codex", "b", "Coffee is my preference")
    memory.apply(first, [{"text": "Owner likes coffee"}])
    memory.apply(second, [{"text": "Owner likes coffee"}])
    assert len(memory.recall("coffee")) == 1
    assert set(memory.recall("coffee")[0]["source_ids"]) == {first, second}
    memory.delete_source(first)
    fact = memory.recall("coffee")[0]
    assert fact["source_id"] == second
    memory.delete_source(second)
    assert memory.recall("coffee") == []


def test_backup_can_be_opened(memory, tmp_path):
    source = memory.capture("claude", "s/0", "A memory")
    memory.apply(source, [{"text": "A memory"}])
    backup = tmp_path / "backup.sqlite"
    memory.backup(backup)
    with sqlite3.connect(backup) as database:
        assert database.execute("select count(*) from facts").fetchone()[0] == 1


def test_backup_refuses_to_overwrite_existing_file(memory, tmp_path):
    target = tmp_path / "existing.sqlite"
    target.write_text("keep")
    with pytest.raises(FileExistsError):
        memory.backup(target)
    assert target.read_text() == "keep"


def test_restated_fact_keeps_newer_date_against_late_contradiction(memory):
    first = memory.capture("claude", "a", "Seattle 2024")
    memory.apply(first, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2024-01-01"}])
    again = memory.capture("claude", "b", "Seattle 2026")
    memory.apply(again, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2026-01-01"}])
    current = memory.recall("Seattle")
    assert len(current) == 1 and current[0]["occurred_at"] == "2026-01-01"
    late = memory.capture("claude", "c", "Portland 2025")
    memory.apply(late, [{"text": "Lives in Portland", "topic": "owner:residence", "occurred_at": "2025-01-01", "supersedes": current[0]["id"]}])
    assert memory.recall("Seattle")[0]["occurred_at"] == "2026-01-01"


def test_delete_source_owning_linked_facts_succeeds(memory):
    first = memory.capture("claude", "a", "Seattle")
    memory.apply(first, [{"text": "Lives in Seattle", "topic": "owner:residence", "occurred_at": "2024-01-01"}])
    seattle = memory.recall("Seattle")[0]["id"]
    second = memory.capture("claude", "b", "Portland")
    memory.apply(second, [{"text": "Lives in Portland", "topic": "owner:residence", "occurred_at": "2025-01-01", "supersedes": seattle}])
    portland = memory.recall("Portland")[0]["id"]
    third = memory.capture("claude", "c", "Denver")
    memory.apply(third, [{"text": "Lives in Denver", "topic": "owner:residence", "occurred_at": "2026-01-01", "supersedes": portland}])
    with sqlite3.connect(memory.path) as database:
        database.execute("UPDATE facts SET source_id = ? WHERE id = ?", (first, portland))
        database.execute("UPDATE fact_sources SET source_id = ? WHERE fact_id = ?", (first, portland))
    memory.delete_source(first)
    assert memory.recall("Denver")[0]["supersedes"] is None
    assert len(memory.history()) == 1


def test_extraction_candidates_include_related_older_facts(memory):
    old = memory.capture("claude", "old", "Seattle")
    memory.apply(old, [{"text": "Lives in Seattle", "topic": "owner:residence"}])
    for index in range(120):
        source = memory.capture("claude", f"n/{index}", f"note {index}")
        memory.apply(source, [{"text": f"Unrelated note number {index}"}])
    candidates = memory.candidates("I no longer live in Seattle; I moved to Portland.", limit=100)
    assert len(candidates) == 100
    assert candidates[0]["text"] == "Lives in Seattle"


def test_update_supersedes_a_fact_stored_with_a_pre_normalization_key(memory):
    source = memory.capture("test", "old", "old")
    memory.apply(source, [{"text": "Lives in Seattle", "occurred_at": "2025-01-01"}])
    with memory.connect() as database:
        database.execute("UPDATE facts SET topic = 'user:home city'")
    original = memory.recall("Seattle")[0]
    later = memory.capture("test", "new", "new")
    memory.apply(later, [{"text": "Lives in Portland", "topic": "owner:home-city", "occurred_at": "2026-01-01", "supersedes": original["id"]}])
    assert [fact["text"] for fact in memory.recall()] == ["Lives in Portland"]
