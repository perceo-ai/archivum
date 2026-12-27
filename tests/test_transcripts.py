import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import memory as memory_module
from archivum_v2 import delete_session_text, migrations, session_schema
from archivum_v2.api import create_app, process_pending
from archivum_v2.error_redaction import redact_error
from archivum_v2.memory import CURRENT, FACT_SELECT, PERMISSIONS, Memory
from archivum_v2.transcripts import ERROR_BYTES, WINDOW_CHARS, Transcripts, parse_audiences

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
COMPANY = "company"


def at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat()


def chunk(role, text, minutes=0):
    return {"role": role, "text": text, "at": at(minutes)}


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("alice", "Alice")
    memory.upsert_user("bob", "Bob")
    return memory


def save(transcripts, external_id, chunks, *, scope_id="private:owner", author_id="owner", session_id="s1", **meta):
    text = "\n\n".join(f"{item['role']}: {item['text']}" for item in chunks if item["role"] != "error") or "user: x"
    return transcripts.memory.capture("claude", external_id, text, scope_id=scope_id, author_id=author_id, session_id=session_id,
                                      on_insert=transcripts.recorder(chunks, scope_id), **meta)


def excerpts(hits):
    return " ".join(hit["excerpt"] for hit in hits)


# Setting

def test_audiences_setting_is_off_by_default_and_rejects_unknown_names():
    assert parse_audiences("") == frozenset()
    assert parse_audiences(None) == frozenset()
    assert parse_audiences(" private , company") == {"private", "company"}
    with pytest.raises(ValueError):
        parse_audiences("everyone")


def test_nothing_is_stored_or_readable_while_the_setting_is_off(memory):
    off = Transcripts(memory)
    save(off, "one", [chunk("user", "zebra question")])
    with memory.connect() as database:
        assert database.execute("SELECT COUNT(*) FROM source_chunks").fetchone()[0] == 0
    for read in (lambda: off.search("zebra"), lambda: off.get_session("x:0")):
        with pytest.raises(PermissionError):
            read()


def test_earlier_sources_are_not_backfilled_when_the_setting_is_turned_on(memory):
    save(Transcripts(memory), "one", [chunk("user", "zebra question")])
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", "zebra question")])  # the hook retries the same capture
    assert on.search("zebra") == []


# Storage limits

def test_chunks_are_redacted_and_error_text_is_capped(memory):
    on = Transcripts(memory, {"private"})
    secret = "sk-ant-" + "a1b2c3d4" * 4
    save(on, "one", [chunk("user", f"why does zebra fail with {secret}"),
                     chunk("error", f"DATABASE_URL=postgres://x\nzebra crashed {secret} " + "é" * 5000)])
    with memory.connect() as database:
        rows = database.execute("SELECT role, text FROM source_chunks ORDER BY id").fetchall()
    assert all(secret not in row["text"] and "postgres://x" not in row["text"] for row in rows)
    errors = [row["text"] for row in rows if row["role"] == "error"]
    assert sum(len(text.encode()) for text in errors) <= ERROR_BYTES == 2048
    assert "zebra crashed" in errors[0]


def test_a_secret_across_a_chunk_boundary_is_redacted_before_splitting(memory):
    on = Transcripts(memory, {"private"})
    secret = "ghp_" + "Z9y8X7w6" * 5
    save(on, "one", [chunk("assistant", "a " * 990 + secret + " tail zebra " + "b " * 3000)])
    with memory.connect() as database:
        texts = [row[0] for row in database.execute("SELECT text FROM source_chunks ORDER BY id")]
    assert len(texts) > 1
    assert "Z9y8" not in "".join(texts)


def test_chunks_without_a_valid_time_or_with_another_role_are_not_stored(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [{"role": "user", "text": "zebra undated", "at": None}, {"role": "user", "text": "zebra bad", "at": "soon"},
                     {"role": "tool", "text": "zebra output", "at": at(0)}, chunk("user", "zebra good")])
    assert [hit["excerpt"] for hit in on.search("zebra")] == ["zebra good"]


def test_error_text_never_reaches_the_extractor(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", "please fix it"), chunk("error", "zebra-traceback")])
    seen = []
    process_pending(memory, lambda text, candidates: seen.append(text) or [])
    assert seen and all("zebra-traceback" not in text for text in seen)
    assert "zebra-traceback" in excerpts(on.search("traceback"))


# Search and filters

def test_search_finds_a_hit_with_its_origin_and_marks_it_untrusted(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("error", "sqlite3.OperationalError: database is locked", 3)],
         repo_id="git@github.com:hexera/Queue.git", branch="fix/lock")
    hit, = on.search("operationalerror locked")
    assert "database is locked" in hit["excerpt"]
    assert {key: hit[key] for key in ("role", "author", "agent", "repo", "branch", "trust")} == {
        "role": "error", "author": "owner", "agent": "claude", "repo": "github.com/hexera/queue", "branch": "fix/lock", "trust": "untrusted"}
    assert hit["at"].startswith("2026-12-01T09:03")


def test_search_filters_by_project_date_and_author(memory):
    on = Transcripts(memory, {"private", COMPANY})
    project = memory.upsert_project("queue", "Queue")
    memory.map_repo("github.com/hexera/queue-service", "queue")
    on.consent("alice", agreed_at=at(-60))
    on.consent("bob", agreed_at=at(-60))
    save(on, "a", [chunk("user", "zebra alpha")], scope_id=COMPANY, author_id="alice", project_id=project["id"])
    save(on, "b", [chunk("user", "zebra beta", 60 * 24)], scope_id=COMPANY, author_id="bob", session_id="s2", repo_id="github.com/hexera/queue-service")
    save(on, "c", [chunk("user", "zebra gamma", 60 * 48)], scope_id=COMPANY, author_id="bob", session_id="s3", repo_id="github.com/hexera/other")

    def found(**filters):
        return {hit["excerpt"].split()[-1] for hit in on.search("zebra", scope_id=COMPANY, **filters)}

    assert found() == {"alpha", "beta", "gamma"}
    assert found(project="queue") == {"alpha", "beta"}
    assert found(project="hexera/other") == found(project="github.com/hexera/other") == found(project="other") == {"gamma"}
    assert found(project="unknown") == set()
    assert found(author="bob") == {"beta", "gamma"}
    assert found(author="nobody") == set()
    assert found(since="2026-12-02") == {"beta", "gamma"}
    assert found(until="2026-12-02") == {"alpha", "beta"}  # a bare end date includes that day
    assert found(since="2026-12-02", until="2026-12-02", author="bob") == {"beta"}
    with pytest.raises(ValueError):
        on.search("zebra", scope_id=COMPANY, since="last week")
    with pytest.raises(ValueError):
        on.search("  ", scope_id=COMPANY)
    assert len(on.search("zebra", scope_id=COMPANY, limit=1)) == 1


def ranked_repos(on, query, **options):
    return [hit["repo"].rsplit("/", 1)[1] for hit in on.search(query, **options)]


def test_the_current_project_ranks_first_among_comparable_matches(memory):
    on = Transcripts(memory, {"private"})
    for n, repo in enumerate(("mine", "other", "other", "mine", "other")):
        save(on, str(n), [chunk("user", "zebra timeout", n)], session_id=str(n), repo_id=f"github.com/hexera/{repo}")
    assert ranked_repos(on, "zebra timeout") == ["other", "mine", "other", "other", "mine"]  # newest first when equal
    assert ranked_repos(on, "zebra timeout", current="mine") == ["mine", "mine", "other", "other", "other"]
    assert ranked_repos(on, "zebra timeout", current="github.com/hexera/mine")[:2] == ["mine", "mine"]
    assert ranked_repos(on, "zebra timeout", current="unknown") == ranked_repos(on, "zebra timeout")


def test_a_strong_match_elsewhere_beats_weak_ones_in_the_current_project(memory):
    on = Transcripts(memory, {"private"})
    for n in range(12):
        save(on, f"weak{n}", [chunk("user", f"timeout while doing other thing {n}", n)], session_id=f"w{n}", repo_id="github.com/hexera/mine")
    save(on, "strong", [chunk("error", "zebra broker timeout refused connection")], session_id="s", repo_id="github.com/hexera/other")
    assert ranked_repos(on, "zebra broker timeout refused", current="mine")[0] == "other"


def test_equal_matches_in_the_current_project_never_crowd_out_every_other_one(memory):
    on = Transcripts(memory, {"private"})
    for n in range(12):
        save(on, f"mine{n}", [chunk("error", "zebra broker timeout", n)], session_id=f"m{n}", repo_id="github.com/hexera/mine")
    save(on, "fixed", [chunk("error", "zebra broker timeout")], session_id="s", repo_id="github.com/hexera/other")
    assert ranked_repos(on, "zebra broker timeout", current="mine", limit=5) == ["mine"] * 4 + ["other"]
    assert ranked_repos(on, "zebra broker timeout", current="mine", limit=1) == ["mine"]
    assert ranked_repos(on, "zebra broker timeout", current="mine", project="mine", limit=5) == ["mine"] * 5


# Sessions

def test_get_session_returns_a_bounded_window_across_captures(memory):
    on = Transcripts(memory, {"private"})
    save(on, "turn1", [chunk("user", f"message {n}", n) for n in range(5)])
    save(on, "turn2", [chunk("assistant", "zebra answer", 10), chunk("user", "after one", 11), chunk("user", "after two", 12)])
    save(on, "other", [chunk("user", "unrelated session", 10)], session_id="s2")
    hit, = on.search("zebra")
    window = on.get_session(hit["id"], before=2, after=1)
    assert [item["text"] for item in window["chunks"]] == ["message 3", "message 4", "zebra answer", "after one"]
    assert window["more_before"] and window["more_after"] and window["trust"] == "untrusted"
    everything = on.get_session(hit["id"], before=500, after=500)
    assert len(everything["chunks"]) == 8 and not everything["more_before"] and not everything["more_after"]
    assert "unrelated" not in str(everything)


def test_get_session_is_bounded_in_size(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", f"zebra{n} " + "word " * 390, n) for n in range(41)])
    hit, = on.search("zebra20")
    window = on.get_session(hit["id"], before=99, after=99)
    assert sum(len(item["text"]) for item in window["chunks"]) <= WINDOW_CHARS
    assert any("zebra20 " in item["text"] for item in window["chunks"])
    assert window["more_before"] and window["more_after"]


def test_two_people_reusing_a_session_id_do_not_share_a_window(memory):
    on = Transcripts(memory, {COMPANY})
    on.consent("alice", agreed_at=at(-1))
    on.consent("bob", agreed_at=at(-1))
    save(on, "a", [chunk("user", "zebra alice")], scope_id=COMPANY, author_id="alice")
    save(on, "b", [chunk("user", "bob text")], scope_id=COMPANY, author_id="bob")
    hit, = on.search("zebra", scope_id=COMPANY)
    assert [item["text"] for item in on.get_session(hit["id"], scope_id=COMPANY)["chunks"]] == ["zebra alice"]


# Isolation and policy

def test_company_results_are_identical_with_and_without_private_text(tmp_path):
    def results(with_private):
        memory = Memory(tmp_path / f"{with_private}.sqlite")
        memory.upsert_user("alice", "Alice")
        on = Transcripts(memory, {"private", COMPANY})
        on.consent("alice", agreed_at=at(-1))
        if with_private:
            for n in range(30):
                save(on, f"p{n}", [chunk("user", "zebra locked private-canary " * 3)], session_id="s1", repo_id="github.com/hexera/queue")
        for n, text in enumerate(("zebra zebra locked", "zebra open", "locked door with many other words", "zebra locked")):
            save(on, f"c{n}", [chunk("user", text, n)], scope_id=COMPANY, author_id="alice", repo_id="github.com/hexera/queue")
        hits = on.search("zebra locked", scope_id=COMPANY)
        window = on.get_session(hits[0]["id"], scope_id=COMPANY)
        for item in (*hits, *window["chunks"]):
            item.pop("id")
        return hits, window

    clean, mixed = results(False), results(True)
    assert mixed == clean
    assert "canary" not in str(mixed)


def test_a_foreign_hit_looks_like_a_missing_one(memory):
    on = Transcripts(memory, {"private", COMPANY})
    save(on, "p", [chunk("user", "zebra private")])
    hit, = on.search("zebra")
    for identifier in (hit["id"], "0" * 32 + ":0", "nonsense", "x:-1", "a:b:c"):
        assert on.get_session(identifier, scope_id=COMPANY) is None
        assert on.get_session(identifier, scope_id="private:bob") is None


def test_company_chunks_need_the_authors_agreement_and_follow_its_withdrawal(memory):
    on = Transcripts(memory, {COMPANY})
    save(on, "before", [chunk("user", "zebra never agreed")], scope_id=COMPANY, author_id="alice")
    on.consent("alice", agreed_at=at(10))
    save(on, "mixed", [chunk("user", "zebra too early", 5), chunk("user", "zebra agreed", 20)], scope_id=COMPANY, author_id="alice", session_id="s2")
    with memory.connect() as database:
        assert [row[0] for row in database.execute("SELECT text FROM source_chunks")] == ["zebra agreed"]
    hit, = on.search("zebra", scope_id=COMPANY)
    on.withdraw("alice")
    assert on.search("zebra", scope_id=COMPANY) == []
    assert on.get_session(hit["id"], scope_id=COMPANY) is None
    on.consent("alice", agreed_at=at(100))  # agreeing again does not republish the earlier text
    assert on.search("zebra", scope_id=COMPANY) == []


def test_turning_a_scope_off_stops_reads_of_stored_chunks(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", "zebra")])
    hit, = on.search("zebra")
    with pytest.raises(PermissionError):
        Transcripts(memory, {COMPANY}).get_session(hit["id"])


def test_deleting_a_source_removes_its_chunks_and_index_entries(memory):
    on = Transcripts(memory, {"private"})
    source = save(on, "one", [chunk("user", "zebra gone")])
    save(on, "two", [chunk("user", "zebra stays", 1)])
    hit = next(hit for hit in on.search("zebra") if "gone" in hit["excerpt"])
    memory.delete_source(source)
    assert [item["excerpt"] for item in on.search("zebra")] == ["zebra stays"]
    assert on.search("gone") == []
    assert on.get_session(hit["id"]) is None
    with memory.connect() as database:
        for (name,) in database.execute("SELECT name FROM sqlite_master WHERE name GLOB 'chunks_fts_*' AND sql LIKE 'CREATE VIRTUAL%'").fetchall():
            database.execute(f"INSERT INTO {name}({name}, rank) VALUES ('integrity-check', 1)")


def test_storing_the_source_and_its_chunks_is_atomic(memory):
    def fail(database, source_id):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        memory.capture("claude", "one", "user: hello", on_insert=fail)
    assert memory.sources() == []


def test_a_stronger_match_elsewhere_beats_the_current_project_for_many_kinds_of_query(memory):
    on = Transcripts(memory, {"private"})
    filler = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa".split()

    def add(key, repo, text):
        save(on, key, [chunk("error", text)], session_id=key, repo_id=f"github.com/me/{repo}")

    for number in range(60):
        add(f"n{number}", f"r{number % 6}", " ".join(filler[(number + step) % 16] for step in range(12)))
    cases = [  # query, partial match here, full match elsewhere
        ("zlocked zdatabase", "zdatabase", "zlocked zdatabase"),
        ("qsqlite qlocked qdatabase", "qlocked qdatabase", "qsqlite qlocked qdatabase"),
        ("wsqlite woperational wdatabase wlocked", "wsqlite wdatabase wlocked", "wsqlite woperational wdatabase wlocked"),
        ("xconn xrefused xopening xredis xsocket xhost", "xconn xrefused xopening xredis xsocket", "xconn xrefused xopening xredis xsocket xhost"),
        ("ytimeout", "ytimeout", "ytimeout ytimeout ytimeout ytimeout"),
    ]
    pad = " ".join(filler[:8])
    for number, (_, here, there) in enumerate(cases):
        add(f"h{number}", "here", f"{here} {pad}")
        add(f"t{number}", "there", f"{there} {pad}")
    add("same-there", "there", f"vequal {pad}")
    add("same-here", "here", f"vequal {pad} golf hotel")
    for query, _, _ in cases:
        assert on.search(query, current="here")[0]["repo"].endswith("/there"), query
    assert on.search("vequal")[0]["repo"].endswith("/there")
    assert on.search("vequal", current="here")[0]["repo"].endswith("/here")  # still first when about as good


# Rewritten transcripts and deletion

def test_a_rewritten_transcript_adds_only_what_is_new(memory):
    on = Transcripts(memory, {"private"})
    first = [chunk("user", "zebra " + "long words " * 400), chunk("error", "zebra failed", 1), chunk("error", "zebra failed", 1)]
    save(on, "one", first)
    save(on, "again", first)
    save(on, "more", [*first, chunk("user", "zebra failed", 1), chunk("user", "zebra later", 2)])
    save(on, "other", first, session_id="s2")

    def stored(session):
        with memory.connect() as database:
            return [(row[0], row[1][:12]) for row in database.execute(
                "SELECT k.role, k.text FROM source_chunks k JOIN transcript_sources t ON t.source_id = k.source_id WHERE t.session_id = ? ORDER BY k.id", (session,))]

    once = [("user", "zebra long w")] + [entry for entry in stored("s2") if entry[0] == "user"][1:] + [("error", "zebra failed")] * 2
    assert stored("s2") == once
    assert stored("s1") == [*once, ("user", "zebra failed"), ("user", "zebra later")]


def test_capture_never_reads_every_stored_chunk(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", "zebra")])
    ran = []

    def store(database, source_id):
        database.set_trace_callback(ran.append)
        on.recorder([chunk("user", "zebra later", 1)], "private:owner")(database, source_id)
        database.set_trace_callback(None)

    memory.capture("claude", "two", "user: x", session_id="s1", on_insert=store)
    reads = [query for query in ran if query.startswith("SELECT") and "source_chunks" in query]
    with memory.connect() as database:
        plans = [row[3] for query in reads for row in database.execute(f"EXPLAIN QUERY PLAN {query}")]
    assert plans and not [step for step in plans if step.startswith("SCAN")]


def test_deleting_a_source_erases_its_text_from_the_file(memory):
    on = Transcripts(memory, {"private"})
    for number in range(30):
        save(on, f"n{number}", [chunk("user", f"ordinary words {number}")])
    save(on, "gone", [chunk("user", "wombatuser " * 300), chunk("error", "wombaterror")])
    with memory.connect() as database:
        source, = database.execute("SELECT id FROM sources WHERE external_id = 'gone'").fetchone()
    assert b"wombat" in memory.path.read_bytes()
    memory.delete_source(source)
    assert b"wombat" not in memory.path.read_bytes()


def test_a_search_during_deletion_does_not_fail(memory, monkeypatch):
    on = Transcripts(memory, {"private"})
    save(on, "a", [chunk("user", "zebra question")])
    clause, deletion = Transcripts.project_clause, threading.Thread(target=on.delete_all)

    def delete_meanwhile(*arguments):
        deletion.start()
        deletion.join(1)  # either it finishes now, or it is waiting for this search
        return clause(*arguments)

    monkeypatch.setattr(Transcripts, "project_clause", staticmethod(delete_meanwhile))
    assert [hit["excerpt"] for hit in on.search("zebra", current="alpha")] == ["zebra question"]
    deletion.join(10)
    assert not deletion.is_alive() and on.search("zebra") == []


def test_the_owner_can_delete_all_session_text(memory, monkeypatch, capsys):
    on = Transcripts(memory, {"private", COMPANY})
    on.consent("alice", agreed_at=at(-1))
    for number in range(30):
        source = save(on, f"p{number}", [chunk("user", "zebra question"), chunk("error", f"wombat{number}")])
    save(on, "c", [chunk("error", "wombat company")], scope_id=COMPANY, author_id="alice")
    memory.apply(source, [{"text": "Zebra fact"}])
    monkeypatch.setenv("ARCHIVUM_DB", str(memory.path))
    with pytest.raises(SystemExit):
        delete_session_text.main([])  # says what it would do, and changes nothing
    assert "32" in capsys.readouterr().out and len(on.search("wombat3")) == 1
    delete_session_text.main(["--yes"])
    assert "32" in capsys.readouterr().out
    assert b"wombat" not in memory.path.read_bytes()
    assert on.search("zebra") == [] and on.search("wombat", scope_id=COMPANY) == []
    assert [fact["text"] for fact in memory.recall("zebra")] == ["Zebra fact"] and len(memory.sources()) == 30
    save(on, "new", [chunk("user", "zebra again")])  # and capture goes on working
    assert len(on.search("zebra")) == 1
    delete_session_text.main(["--yes"])
    delete_session_text.main(["--yes"])


def test_the_server_applies_the_stricter_rules_to_errors_only(memory):
    on = Transcripts(memory, {"private"})
    save(on, "one", [chunk("user", "zebra db_pass: visible"), chunk("error", "zebra db_pass: hidden", 1),
                     chunk("error", "zebra tail\n-----END RSA PRIVATE KEY-----", 2), chunk("error", "zebra \ud83d broken", 3)])
    with memory.connect() as database:
        assert [row[0] for row in database.execute("SELECT text FROM source_chunks ORDER BY id")] == [
            "zebra db_pass: visible", "zebra db_pass: [REDACTED]", "zebra \ufffd broken"]


# Migration

def old_database(path, monkeypatch, version=4):
    """A populated database from before schema version 5."""
    with monkeypatch.context() as patch:
        patch.setattr("archivum_v2.memory.migrate_session_search", lambda database: None)
        memory = Memory(path)
        source = memory.capture("claude", "legacy", "user: legacy zebra")
        memory.apply(source, [{"text": "Legacy zebra fact"}])
    with sqlite3.connect(path) as database:
        database.execute(f"PRAGMA user_version = {version}")
        database.execute("DROP TABLE IF EXISTS schema_steps")  # recorded from version 5 on
        if version < 4:
            database.execute("DROP TABLE company_settings")
        assert not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'source_chunks'").fetchone()


def core_rows(path):
    with sqlite3.connect(path) as database:
        return [database.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in ("sources", "facts", "fact_sources")]


def test_migration_keeps_rows_adds_no_chunks_and_can_run_twice(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    old_database(path, monkeypatch)
    before = core_rows(path)
    for _ in range(2):
        memory = Memory(path)
    assert core_rows(path) == before
    assert Transcripts(memory, {"private"}).search("zebra") == []
    with memory.connect() as database:
        session_schema.migrate(database)  # the step itself is safe to repeat
        assert database.execute("PRAGMA user_version").fetchone()[0] == migrations.CURRENT_SCHEMA_VERSION


def test_migration_does_not_change_how_ordinary_reads_run(tmp_path, monkeypatch):
    def plans(path):
        with sqlite3.connect(path) as database:
            return [[row[3] for row in database.execute(f"EXPLAIN QUERY PLAN {query}")] for query in (
                f"SELECT topic FROM facts f WHERE f.scope_id = 'private:owner' AND topic IS NOT NULL AND {CURRENT}",
                f"{FACT_SELECT} WHERE f.scope_id = 'private:owner' AND {CURRENT} ORDER BY f.recorded_at DESC LIMIT 40",
                "SELECT * FROM sources WHERE scope_id = 'private:owner' ORDER BY recorded_at DESC")]

    path = tmp_path / "old.sqlite"
    old_database(path, monkeypatch)
    before = plans(path)
    Memory(path)
    assert plans(path) == before


def test_migration_interrupted_at_every_statement_rolls_back_and_restarts(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    old_database(path, monkeypatch)
    before = core_rows(path)
    for stop in range(len(session_schema.STATEMENTS) + 1):
        def interrupted(database, stop=stop):
            for statement in session_schema.STATEMENTS[:stop]:
                database.execute(statement)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr("archivum_v2.memory.migrate_session_search", interrupted)
            with pytest.raises(KeyboardInterrupt):
                Memory(path)
        with sqlite3.connect(path) as database:
            assert database.execute("PRAGMA user_version").fetchone()[0] < 5
            assert not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'source_chunks'").fetchone()
        assert core_rows(path) == before
    Memory(path)
    assert core_rows(path) == before


def open_with_steps(monkeypatch, path, change):
    """Open the database with version 5's code, after changing its list of versions."""
    real = memory_module.run_migrations
    with monkeypatch.context() as patch:
        patch.setattr(memory_module, "run_migrations", lambda database, steps: real(database, *change([step for step in steps if step[0] <= 5])))
        Memory(path)


def recorded_steps(path):
    with sqlite3.connect(path) as database:
        return ([row[0] for row in database.execute("SELECT version FROM schema_steps ORDER BY version")],
                database.execute("PRAGMA user_version").fetchone()[0])


def test_a_database_that_skipped_version_four_is_refused_untouched(tmp_path, monkeypatch):
    path = tmp_path / "brain.sqlite"
    old_database(path, monkeypatch, version=3)
    open_with_steps(monkeypatch, path, lambda steps: ([step for step in steps if step[0] != 4],))
    assert recorded_steps(path) == ([1, 2, 3, 5], 5)
    with sqlite3.connect(path) as database:
        old = list(database.iterdump())
    with pytest.raises(migrations.SkippedMigration, match="never ran version 4. "):
        Memory(path)
    with sqlite3.connect(path) as database:
        assert list(database.iterdump()) == old


@pytest.mark.parametrize("version", [3, 4])  # neither recorded its own steps
def test_a_database_upgraded_in_order_records_version_five_and_is_accepted(tmp_path, monkeypatch, version):
    path = tmp_path / "brain.sqlite"
    old_database(path, monkeypatch, version=version)
    for _ in range(2):
        open_with_steps(monkeypatch, path, lambda steps: (steps,))
        assert recorded_steps(path) == ([1, 2, 3, 4, 5], 5)
    ran = []
    for _ in range(2):  # the next version accepts it, and runs once
        open_with_steps(monkeypatch, path, lambda steps: ([*steps, (6, lambda database: ran.append(6))], 6))
        assert recorded_steps(path) == ([1, 2, 3, 4, 5, 6], 6)
    assert ran == [6]


def test_the_approval_column_is_added_once_and_defaults_to_no(tmp_path, monkeypatch):
    path = tmp_path / "brain.sqlite"
    old_database(path, monkeypatch)
    with sqlite3.connect(path) as database:
        assert "permissions" not in [row[1] for row in database.execute("PRAGMA table_info(clients)")]
        database.execute("INSERT INTO clients(id, label, role, token_hash, created_at) VALUES ('old', 'old', 'agent', 'x', 'now'), ('own', 'own', 'owner', 'y', 'now')")
    for _ in range(2):
        memory = Memory(path)
        with memory.connect() as database:
            session_schema.migrate(database)
    assert {client["id"]: client["permissions"] for client in memory.clients()} == {"old": [], "own": list(PERMISSIONS)}


# Approval per token

def test_only_approved_agents_and_the_owner_may_read_sessions(memory):
    on = Transcripts(memory, {"private", COMPANY})
    save(on, "one", [chunk("user", "zebra question")])
    owner, agent, other = (memory.issue_client(name, role) for name, role in (("owner", "owner"), ("agent", "agent"), ("other", "agent")))
    company = memory.issue_client("b", "agent", scope_id=COMPANY, user_id="bob")
    as_ = {name: {"Authorization": f"Bearer {client['token']}"} for name, client in
           (("owner", owner), ("agent", agent), ("other", other), ("company", company))}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False, transcripts=on)) as client:
        hit = client.get("/v1/search?q=zebra", headers=as_["owner"]).json()[0]["id"]

        def reads(name):
            return [client.get(path, headers=as_[name]).status_code for path in ("/v1/search?q=zebra", f"/v1/sessions/{hit}")]

        def decide(target, approved, name="owner"):
            return client.post(f"/v1/clients/{target}/permissions", headers=as_[name], json={"permission": "sessions", "granted": approved})

        def listed():
            return {item["id"]: "sessions" in item["permissions"] for item in client.get("/v1/clients", headers=as_["owner"]).json()}

        assert reads("agent") == [403, 403] and reads("company") == [403, 403] and reads("owner") == [200, 200]
        assert "not approved" in client.get("/v1/search?q=zebra", headers=as_["agent"]).json()["detail"]
        assert listed() == {owner["id"]: True, agent["id"]: False, other["id"]: False}
        assert decide(agent["id"], True, "agent").status_code == 403  # an agent cannot approve itself
        assert decide(agent["id"], True).json() == {"id": agent["id"], "permissions": ["sessions"]}
        assert listed()[agent["id"]] is True
        assert reads("agent") == [200, 200] and reads("other") == [403, 403]
        assert decide(agent["id"], False).json()["permissions"] == []
        assert reads("agent") == [403, 403] and listed()[agent["id"]] is False
        # Unknown, another audience's, the owner's own and revoked tokens cannot be changed.
        memory.revoke_client(other["id"])
        assert [decide(target, True).status_code for target in ("missing", company["id"], owner["id"], other["id"])] == [404] * 4
        assert reads("company") == [403, 403]
        unknown = client.post(f"/v1/clients/{agent['id']}/permissions", headers=as_["owner"], json={"permission": "everything", "granted": True})
        assert unknown.status_code == 422


def test_permissions_are_granted_and_withdrawn_independently(memory, monkeypatch):
    monkeypatch.setattr(memory_module, "PERMISSIONS", ("sessions", "pages"))
    agent, owner = memory.issue_client("a", "agent"), memory.issue_client("o", "owner")
    held = lambda client: memory.authenticate(client["token"])["permissions"]
    for name, granted, expected in (("pages", True, ["pages"]), ("sessions", True, ["sessions", "pages"]), ("sessions", True, ["sessions", "pages"]),
                                    ("pages", False, ["sessions"]), ("pages", False, ["sessions"]), ("sessions", False, [])):
        assert memory.set_permission(agent["id"], name, granted) == expected == held(agent)
    assert held(owner) == ["sessions", "pages"]
    memory.set_permission(agent["id"], "pages", True)
    monkeypatch.setattr(memory_module, "PERMISSIONS", ("sessions",))
    assert held(agent) == []  # a name this version does not know grants nothing


def test_console_shows_and_changes_permissions(memory):
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        html = client.get("/").text
    assert "/permissions`" in html and "client.permissions" in html


# HTTP

def test_http_search_is_off_by_default(memory):
    headers = {"Authorization": f"Bearer {memory.issue_client('owner', 'owner')['token']}"}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        body = {"agent": "claude", "external_id": "1", "text": "user: zebra", "session_id": "s1", "chunks": [chunk("user", "zebra")]}
        assert client.post("/v1/sources", headers=headers, json=body).status_code == 202
        assert client.get("/v1/search?q=zebra", headers=headers).status_code == 403
        assert client.get("/v1/sessions/x:0", headers=headers).status_code == 403
    with memory.connect() as database:
        assert database.execute("SELECT COUNT(*) FROM source_chunks").fetchone()[0] == 0


def test_http_capture_search_and_window(memory):
    agent, member = memory.issue_client("agent", "agent"), memory.issue_client("b", "agent", scope_id=COMPANY, user_id="bob")
    memory.set_permission(agent["id"], "sessions", True)
    memory.set_permission(member["id"], "sessions", True, scope_id=COMPANY)
    headers, company = ({"Authorization": f"Bearer {client['token']}"} for client in (agent, member))
    app = create_app(memory, lambda text, candidates: [], worker=False, transcripts=Transcripts(memory, {"private", COMPANY}))
    with TestClient(app) as client:
        body = {"agent": "claude", "external_id": "1", "text": "user: zebra", "session_id": "s1",
                "chunks": [chunk("user", "zebra"), chunk("error", "zebra exploded", 1)]}
        assert client.post("/v1/sources", headers=headers, json=body).status_code == 202
        assert client.get("/v1/search?q=zebra").status_code == 401
        response = client.get("/v1/search?q=exploded", headers=headers)
        assert response.headers["cache-control"] == "no-store"
        hit, = response.json()
        window = client.get(f"/v1/sessions/{hit['id']}?before=1&after=0", headers=headers)
        assert window.headers["cache-control"] == "no-store"
        assert [item["text"] for item in window.json()["chunks"]] == ["zebra", "zebra exploded"]
        assert client.get("/v1/search?q=exploded&current=queue", headers=headers).json() == [hit]
        assert client.get("/v1/search?q=", headers=headers).status_code == 422
        assert client.get("/v1/search?q=zebra", headers=company).json() == []
        foreign, missing = (client.get(f"/v1/sessions/{key}", headers=company) for key in (hit["id"], "0" * 32 + ":0"))
        assert (foreign.status_code, foreign.json()) == (missing.status_code, missing.json()) == (404, {"detail": "Session not found"})
        assert client.post("/v1/sources", headers=company, json=body).status_code == 403
