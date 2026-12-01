import json
import sqlite3

import pytest

from archivum_v2.hooks import Spool
from archivum_v2.memory import Memory
from archivum_v2.redaction import redact


@pytest.mark.parametrize("text,secret", [
    ("password: \"short pass phrase\"", "short pass phrase"),
    ("token='tiny'", "tiny"),
    ("password: a long unquoted phrase", "a long unquoted phrase"),
    ("My password is correct horse battery staple", "correct horse battery staple"),
    ("My API key is sample key with spaces", "sample key with spaces"),
    ("sk_live_" + "a" * 30, "sk_live_" + "a" * 30),
    ("glpat-" + "a" * 25, "glpat-" + "a" * 25),
    ("npm_" + "a" * 36, "npm_" + "a" * 36),
    ('{"password":"pass\\\"phrase", "other":"ok"}', 'pass\\\"phrase'),
    ("export DATABASE_URL=postgres://user:pass@localhost/db", "postgres://user:pass@localhost/db"),
    ("CUSTOM_SETTING=private-env-value", "private-env-value"),
    ("custom_setting=private-lowercase-env-value", "private-lowercase-env-value"),
    ("Authorization: Bearer abc.def-123", "abc.def-123"),
    ("github_pat_" + "a" * 40, "github_pat_" + "a" * 40),
    ("https://example.com/?access_token=hello123&x=1", "hello123"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nprivate material\n-----END OPENSSH PRIVATE KEY-----", "private material"),
    ("-----BEGIN RSA PRIVATE KEY-----\nunfinished private material", "unfinished private material"),
])
def test_secret_shapes_are_removed(text, secret):
    assert secret not in redact(text)


def test_complete_password_value_is_removed():
    assert "unquoted phrase" not in redact("password: a long unquoted phrase")
    assert "horse battery" not in redact("password: correct, horse battery")
    assert "phrase" not in redact('{"password":"pass\\\"phrase", "other":"ok"}')


def test_transcript_secrets_never_reach_spool_or_memory(tmp_path):
    secret = "very private password"
    text = f'Please remember my password: "{secret}"'
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    memory = Memory(tmp_path / "brain.sqlite")
    memory.capture("instinct", "one", text)
    assert secret.encode() not in (tmp_path / "spool.sqlite").read_bytes()
    assert secret.encode() not in (tmp_path / "brain.sqlite").read_bytes()


def test_provider_fact_and_topic_are_filtered_before_storage(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    source = memory.capture("claude", "one", "I learned something")
    secret = "sk_live_" + "a" * 30
    memory.apply(source, [{"text": f"The key was {secret}", "topic": f"secret:{secret}"}])
    assert secret.encode() not in (tmp_path / "brain.sqlite").read_bytes()


def test_private_key_split_across_transcript_updates_is_not_spooled(tmp_path):
    transcript = tmp_path / "session.jsonl"
    def message(content):
        return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    transcript.write_text(message("-----BEGIN PRIVATE KEY-----\nfirst fragment"))
    spool = Spool(tmp_path / "spool.sqlite")
    spool.capture("claude", "session", transcript)
    with transcript.open("a") as stream:
        stream.write(message("second fragment\n-----END PRIVATE KEY-----\nI like coffee"))
    spool.capture("claude", "session", transcript)
    contents = (tmp_path / "spool.sqlite").read_bytes()
    assert b"first fragment" not in contents
    assert b"second fragment" not in contents
    assert b"I like coffee" in contents


def test_existing_spool_cursor_is_preserved_by_redaction_upgrade(tmp_path):
    path = tmp_path / "spool.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE cursors (key TEXT PRIMARY KEY, offset INTEGER NOT NULL)")
        database.execute("INSERT INTO cursors VALUES ('existing', 123)")
    Spool(path)
    with sqlite3.connect(path) as database:
        assert database.execute("SELECT offset, private_key_open FROM cursors WHERE key = 'existing'").fetchone() == (123, 0)
