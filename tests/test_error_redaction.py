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
    # From the second review.
    "python command, attached flag": "Command '['mysql', '-pSECRETaa1']' returned non-zero exit status 1",
    "python command, long flag": "Command '['psql', '--password', 'SECRETaa1']' returned non-zero exit status 1",
    "python command, spaces": "['tool', '--api-key', 'first SECRETaa1', 'x']",
    "json command": '["psql", "--password", "SECRETaa1"]',
    "python command, short flag": "['docker', 'login', '-u', 'me', '-p', 'SECRETaa1']",
    "python command, user": "['curl', '-u', 'me:SECRETaa1', 'https://h']",
    "kubernetes": "- name: DB_PASSWORD\n  value: SECRETaa1",
    "kubernetes json": '{"name": "DB_PASSWORD",\n   "value": "SECRETaa1"}',
    "python name and value": "{'name': 'DB_PASSWORD', 'value': 'SECRETaa1'}",
    "xml attributes": '<add key="DbPassword" value="SECRETaa1" />',
    "xml": "<password>SECRETaa1</password>",
    "xml with attributes": '<db:password type="text">first SECRETaa1</db:password>',
    "netrc": "machine h login u password SECRETaa1",
    "netrc lines": "machine h\n  login u\n  password SECRETaa1",
    "named in a sentence": "Invalid password SECRETaa1 for user bob",
    "coloured name": "\x1b[31mpassword\x1b[0m: SECRETaa1",
    "coloured env": "\x1b[1;32mDB_PASS\x1b[0m=SECRETaa1",
    "coloured inside": "DB_\x1b[KPASS\x1b[38:5:1m=\x1b[4mSECRETaa1",
    "terminal title": "pass\x1b]0;title\x07word: SECRETaa1",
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
    "FAILED tests/test_auth.py::test_login - AssertionError: assert 401 == 200",
    "tokenizer.py:88: ValueError: bad input",
    "src/auth/session-token.ts:12:5 - error TS2322: Type 'string' is not assignable",
    "credentials.go:7:2: undefined: Open",
    "Command '['mkdir', '-p', 'build']' returned non-zero exit status 1",
    "FATAL: password authentication failed for user \"me\"",
    "SyntaxError: invalid token in line 4",
])
def test_ordinary_errors_stay_readable(text):
    assert redact_error(text) == text


@pytest.mark.parametrize("text", [
    "secrets/token.txt:SECRETaa1",  # only source files are taken as file names
    "auth.py: password: SECRETaa1",
    "test_auth.py:3:DB_PASS=SECRETaa1",
    '"auth.py": "SECRETaa1"',
])
def test_a_file_name_does_not_shield_a_secret(text):
    assert "SECRETaa1" not in redact_error(text)


def test_colours_are_removed():
    assert redact_error("\x1b[1;31mFAILED\x1b[0m in 3s") == "FAILED in 3s"


def test_broken_characters_are_replaced():
    assert redact_error(json.loads(r'"bad \ud83d cut \ud83d\ude00"')) == "bad \ufffd cut \U0001f600"


def test_message_redaction_is_unchanged():
    kept = [SHAPES[name] for name in ("yaml", "basic auth", "cookie")]
    assert [redact(text) for text in kept] == kept


def test_redaction_time_grows_with_length_only():
    begun = time.perf_counter()
    for text in ("a" * 10**6, "A" * 10**6, "://" * 300000, "pass" * 250000, "-p " * 300000, '"' * 10**6, "password=\\\"" * 90000, "aA1" * 300000, "\n" * 10**6,
                 "\x1b[" * 300000, "\x1b]" * 300000, "<pass" * 200000, "<pass>" * 200000, "'-pass', " * 100000, "login a password " * 60000,
                 "pass value " * 90000, "invalid password " * 60000, "mysql '-p', " * 80000, "auth.py" * 140000):
        redact_error(text)
    assert time.perf_counter() - begun < 5
