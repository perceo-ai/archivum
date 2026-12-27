"""Tool errors get stricter redaction than messages, whose redaction stays as it was."""
import json
import time

import pytest

from archivum_v2.error_redaction import redact_error
from archivum_v2.redaction import redact

BODY = "MIIEpAIBAAKCAQEA7bq0w9X1secretsecretsecretKJHGFDSApoiuytrewqZXCV"

SHAPES = {
    # The 16 shapes from the independent review.
    "plain env": "AWS_SECRET_ACCESS_KEY=SECRETaa1",
    "grep -n env": ".env:3:AWS_SECRET_ACCESS_KEY=SECRETaa1",
    "cat -n env": "     3\tDB_PASS=SECRETaa1",
    "diff env": "+DB_PASS=SECRETaa1",
    "yaml": "  db_pass: SECRETaa1",
    "basic auth": "> Authorization: Basic SECRETaa1",
    "attached flag": "mysql -u root -pSECRETaa1 failed",
    "long flag": "psql --password SECRETaa1",
    "json": '{"password": "SECRETaa1"}',
    "url": "postgres://u:SECRETaa1@h/db",
    "web token": "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTRUNSRVQifQ.SECRETaa1",
    "key tail": "SECRETaa1keybody\n-----END RSA PRIVATE KEY-----",
    "slack webhook": "https://hooks.slack.com/services/T0/B0/SECRETaa1",
    "printenv": 'declare -x DB_PASS="SECRETaa1"',
    "docker env": '"Env": ["DB_PASS=SECRETaa1"]',
    "cookie": "< Set-Cookie: session=SECRETaa1; Path=/",
    # Close relatives of them.
    "spaces in an env value": ".env:3:DB_PASS=first SECRETaa1",
    "escaped json": '{\\"client_secret\\": \\"SECRETaa1\\", \\"a\\": 1}',
    "yaml block": "db_password: |\n    first\n    SECRETaa1",
    "colon password in url": "redis://:SECRETaa1@h:6379",
    "slash in url password": "postgres://u:ab/SECRETaa1@h/db",
    "token in url": "fatal: unable to access 'https://SECRETaa1@github.com/a/b'",
    "url query": "GET https://h/a?X-Amz-Signature=SECRETaa1&b=1 failed",
    "short flag": "docker login -u me -p SECRETaa1 failed",
    "curl user": "curl -u me:SECRETaa1 https://h",
    "equals flag": "tool --api-key=SECRETaa1",
    "quoted flag": "tool --auth-token 'first SECRETaa1'",
    "api key header": "x-api-key: SECRETaa1",
    "bare basic": "sent Basic U0VDUkVUaa1SECRETaa1==",
    "connection string": "Server=h;Uid=me;Pwd=SECRETaa1;",
    "opaque": "got x9KfSECRETaa1Lq82mZpQvT7rYbNw3Hd",
    "ruby hash": ":password=>\"SECRETaa1\"",
}


@pytest.mark.parametrize("shape", SHAPES)
def test_secret_shapes_do_not_survive_in_tool_errors(shape):
    safe = redact_error(f"Exit code 2\n{SHAPES[shape]}\ngrep: missing: No such file")
    assert "SECRETaa1" not in safe
    if shape != "key tail":
        assert "Exit code 2" in safe and "No such file" in safe
    assert redact_error(safe) == safe  # the server redacts what the hook already redacted


@pytest.mark.parametrize("text", [
    f"{BODY}\n-----END RSA PRIVATE KEY-----",
    f"{BODY}\n{BODY}\nmiddle of a key",
    f"  12\t{BODY}\n  13\t{BODY}",
    f"+{BODY}\n+{BODY}\n",
    f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n\n{BODY}",
    f"{BODY}\\n{BODY}\\n",
    "-----END OPENSSH PRIVATE KEY",
])
def test_an_error_that_looks_like_part_of_a_key_is_dropped(text):
    assert redact_error("Exit code 1\n" + text) == ""


@pytest.mark.parametrize("text", [
    "sqlite3.OperationalError: database is locked",
    "ModuleNotFoundError: No module named 'archivum_v2.transcripts'",
    "cat: /Users/me/Projects/App2/src/Main.java: No such file or directory",
    "error: pathspec 'fix/lock' did not match any file(s) known to git",
    "fatal: bad object 139f07adb10a2a2cb312550b233d12318a580f3c",
    "FAILED tests/test_api.py::test_a_very_long_name_for_a_test_that_says_what_it_checks_2 - assert 1 == 2",
    "3 failed, 12 passed in 4.31s",
    "fatal: Authentication failed for 'https://github.com/a/b.git/'",
    "npm ERR! code ELIFECYCLE\nnpm ERR! errno 1",
    "TypeError: unsupported operand type(s) for +: 'int' and 'str'\n  File \"/srv/app.py\", line 12, in run",
    "Author: someone\nDate: today",
])
def test_ordinary_errors_stay_readable(text):
    assert redact_error(text) == text


def test_broken_characters_are_replaced():
    assert redact_error(json.loads(r'"bad \ud83d cut \ud83d\ude00"')) == "bad \ufffd cut \U0001f600"


def test_message_redaction_is_unchanged():
    kept = [SHAPES[name] for name in ("yaml", "basic auth", "cookie")]
    assert [redact(text) for text in kept] == kept


def test_redaction_time_grows_with_length_only():
    begun = time.perf_counter()
    for text in ("a" * 10**6, "A" * 10**6, "://" * 300000, "pass" * 250000, "-p " * 300000, '"' * 10**6, "password=\\\"" * 90000, "aA1" * 300000, "\n" * 10**6):
        redact_error(text)
    assert time.perf_counter() - begun < 5
