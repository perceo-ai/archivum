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
          "ghp_" + "a1" * 18, "eyJhbGciOiJI." + "eyJzdWIiOiIx." + "SflKxwRJSMeK"]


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
             "|---|---|\n", "x = 1", "[REDACTED]", "\\", "**", "-----BEGIN PGP PRIVATE KEY BLOCK-----", "ya29." + "a" * 12]
    for _ in range(40_000):
        text = "".join(pick.choices(words, k=pick.randint(3, 16)))
        assert redact_page(redact_page(text)) == redact_page(text), repr(text)


@pytest.mark.parametrize("text", ["\n" * 190_000 + "x", "password" + " " * 190_000 + "x", "password " * 21_000, "|" * 190_000, "| password " * 17_000,
                                  "password_" * 21_000, "a" * 190_000, "`" * 190_000, "| password |\n|---|\n" * 9_000, "eyJ" * 60_000, "-----BEGIN " * 17_000,
                                  "A_" * 95_000, "password" + "-" * 190_000, "ya29." * 38_000])
def test_a_hostile_page_is_redacted_quickly(text):
    started = time.perf_counter()
    redact_page(text)
    assert time.perf_counter() - started < 2


def test_tokens_are_recognised_without_a_label():
    shared = ("AKIA", "ghp_")  # the sync script already knows these from import_memories
    assert all(holds_token(f"see {token} here") for token in TOKENS if not token.startswith(shared))
    assert not holds_token("password: hunter2 and max_retries = 5")
