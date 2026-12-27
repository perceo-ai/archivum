"""What is cut from vault pages: more credential shapes than captures, but ordinary code is left alone."""
import random
import time

import pytest

from archivum_v2.page_redaction import holds_token, redact_page
from archivum_v2.redaction import PATTERNS

VALUE = "Tr0ub4dor-horse"
# Built from pieces, so no scanner takes this file for a leak.
AWS = "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEY"
TOKENS = ["ya29." + "a0AfH6SMBx" * 3, "whsec_" + "MfKQ9r8GKYqrTwjU" * 2, "ASIA" + "IOSFODNN7EXAMPLE", "AKIA" + "IOSFODNN7EXAMPLE",
          "ghp_" + "a1" * 18, "eyJhbGciOiJI." + "eyJzdWIiOiIx." + "SflKxwRJSMeK", "hooks.slack.com/services/" + "T01ABCDEF/B01ABCDEF/" + "a1B2" * 6]


@pytest.mark.parametrize("text, secret", [
    (f"AWS secret access key: {AWS}", AWS),
    (f"aws_secret_access_key = {AWS}", AWS),
    (f"The AWS secret key is {AWS}", AWS),
    (f"**Password**: {VALUE}", VALUE),
    (f"The password `{VALUE}` opens it", VALUE),
    (f"`password`: `{VALUE}`", VALUE),
    (f"password for staging: `{VALUE}`", VALUE),
    (f"| Password | {VALUE} |", VALUE),
    (f"| `DB_PASSWORD` | `{VALUE}` | staging |", VALUE),
    (f"| user | password |\n| --- | :---: |\n| bob | {VALUE} |\n| eve | {VALUE}2 |", VALUE),
    (f"user | password\n--- | ---\nbob | {VALUE}", VALUE),
    (f"- DB_PASSWORD={VALUE}", VALUE),
    (f"    export STRIPE_KEY={VALUE}", VALUE),
    (f"clientSecret = \"{VALUE}\"", VALUE),
    ("-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF\n-----END PGP PRIVATE KEY BLOCK-----\nafter", "lQOYBF"),
    ("-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF", "lQOYBF"),
    *((f"it was {token} then", token) for token in TOKENS),
    (f"mysql --user bob --password {VALUE} db", VALUE),
    (f"run `deploy --api-token '{VALUE} two'` now", VALUE),
    (f"curl -u bob:{VALUE} https://host", VALUE),
    (f"curl -s \\\n  --user 'bob:{VALUE} two' https://host", VALUE),
    ("curl -H 'Authorization: Basic Ym9iOmh1bnRlcjI=' https://host", "Ym9iOmh1bnRlcjI"),
    (f"curl -u bob:'{VALUE}' https://host", VALUE),
    (f'curl --user bob:"{VALUE}" https://host', VALUE),
    (f"curl -u bob:abc'{VALUE}' https://host", VALUE),
    (f"curl -u bob:'${VALUE}' https://host", VALUE),
    (f"curl -u 'bob':'{VALUE}' https://host", VALUE),
    (f"http -a bob:'{VALUE}' example.com", VALUE),
    (f"mysql -ppassword: {VALUE}", VALUE),
    (f"curl -H 'X-Token: abc' \\\n  -u bob:{VALUE} https://host", VALUE),
    (f"http example.com X-Token:abc \\\n  -a bob:{VALUE}", VALUE),
    (f"sshpass -p {VALUE} ssh -p 22 host", VALUE),
    (f"sshpass -v -p'{VALUE} two' ssh host", VALUE),
    (f"mysql -u root -p{VALUE} shop", VALUE),
    (f"mysqldump --single-transaction \\\n  -p\"{VALUE}\" shop > dump.sql", VALUE),
    (f"http -a bob:{VALUE} example.com/items", VALUE),
    (f"https --auth='bob:{VALUE}' example.com", VALUE),
    ('{"Authorization": "Basic Ym9iOmh1bnRlcjI="}', "Ym9iOmh1bnRlcjI"),
])
def test_credentials_in_pages_are_cut(text, secret):
    cut = redact_page(text)
    assert secret not in cut and "REDACTED" in cut
    assert redact_page(cut) == cut


def test_the_rest_of_a_table_row_and_page_survive():
    page = f"# Hosts\n\n| user | password | host |\n|---|---|---|\n| bob | {VALUE} | db1 |\n\nafter"
    assert redact_page(page) == page.replace(VALUE, "[REDACTED]")


@pytest.mark.parametrize("text", [
    "max_retries = 5\nbackoff = 2 * base", "timeout=30", "export PATH=/usr/bin", "cache_key = path.name", "for x in y:\n    total = total + x",
    "max_tokens = 4096", "| retries | 5 |", "| author | alice |", "the keyboard = `qwerty`", "We rotate passwords monthly.", "compass = north",
    "deploy --max-tokens 4096 --sort-key id", "deploy --password $DB_PASSWORD", "curl -u \"$USER:$PASS\" https://host", "docker run -u app:staff image",
    "sshpass -e ssh -p 22 host", "sshpass -p $PASS ssh -p 22 host", "mysql -u root -p shop", "mysql -p\"$PASS\" shop",
    "docker run --name mysql -p3306:3306 mysql:8", "docker run --name mysql -p127.0.0.1:3306:3306/tcp mysql:8", "mysql -P 3306 -h db", "mkdir -p/srv/app", "ls -a http",
    "http -a bob example.com:8080/items", "http://host -a b:c", "git push -u origin HEAD:main", "curl -u bob https://host:8080/", "Authorization: Basic authentication is off", "see https://hooks.slack.com/docs",
    "primary_key = id", "tokenizer: fast", "monkey: banana", "| name | key |\n|---|---|\n| a | b |",
])
def test_ordinary_code_and_prose_are_not_altered(text):
    assert redact_page(text) == text


def test_only_the_any_name_rule_is_left_out_of_the_shared_ones():
    assert len([pattern for pattern, replacement in PATTERNS if pattern.sub(replacement, "retries = 5") != "retries = 5"]) == 1


def test_redacting_twice_changes_nothing_more():
    """The script and the server both redact; a second sync sends nothing only if they agree."""
    pick = random.Random(7)
    words = ["password", "token", "secret key", "DB_PASSWORD", " is ", ": ", "=", "\n", "Bearer ", "abc", "://u:", "p@h", "&", "\"", "'", "`", " ", "|", "| --- |",
             "|---|---|\n", "x = 1", "[REDACTED]", "\\", "**", "-----BEGIN PGP PRIVATE KEY BLOCK-----", "ya29." + "a" * 12,
             "--password ", "curl ", "-u ", "bob:", "sshpass ", "mysql ", "-p ", "-p", "http ", "-a ", "Authorization: Basic ", "Ym9iOmh1", "hooks.slack.com/services/"]
    for _ in range(40_000):
        text = "".join(pick.choices(words, k=pick.randint(3, 16)))
        assert redact_page(redact_page(text)) == redact_page(text), repr(text)


@pytest.mark.parametrize("text", ["\n" * 190_000 + "x", "password" + " " * 190_000 + "x", "password " * 21_000, "|" * 190_000, "| password " * 17_000,
                                  "password_" * 21_000, "a" * 190_000, "`" * 190_000, "| password |\n|---|\n" * 9_000, "eyJ" * 60_000, "-----BEGIN " * 17_000,
                                  "A_" * 95_000, "password" + "-" * 190_000, "ya29." * 38_000,
                                  # Rows that are nearly a table's rule, and a wide table with many short rows.
                                  *(f"password\n|{unit * (190_000 // len(unit))}x" for unit in ("- ", "-", "|-", "|:-", "--- ")),
                                  "|pwd" * 24_000 + "|\n|-|\n" + "|\n" * 45_000,
                                  "--password " * 17_000, "--a-" * 47_000, "curl " * 38_000, "curl -u " * 23_000, "curl -u a:" * 19_000, "-u" * 95_000,
                                  "sshpass " * 23_000, "sshpass -p " * 17_000, "mysql " * 31_000, "mysql -p" * 23_000, "http " * 38_000, "http -a a:" * 19_000,
                                  "sshpass" + " " * 190_000,
                                  "curl " + "\\" * 190_000, "Authorization: Basic " * 9_000, "hooks.slack.com/services/" * 7_600])
def test_a_hostile_page_is_redacted_quickly(text):
    started = time.perf_counter()
    redact_page(text)
    assert time.perf_counter() - started < 2


def test_tokens_are_recognised_without_a_label():
    shared = ("AKIA", "ghp_")  # the sync script already knows these from import_memories
    assert all(holds_token(f"see {token} here") for token in TOKENS if not token.startswith(shared))
    assert not holds_token("password: hunter2 and max_retries = 5")
