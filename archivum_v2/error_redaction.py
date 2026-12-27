"""Redaction for failed tool output, which is far likelier to hold credentials than conversation.

Stricter than `redaction.redact`, and used for nothing else: it would rather lose part of an error
than keep a secret. An error that still looks like it holds part of a key is dropped whole.
"""
import re

from .redaction import redact

# Only the start of an error is kept, so only that much is searched for secrets. Every repeat below
# is bounded too: a tool may print megabytes without a space.
KEPT_CHARS = 16384
HIDDEN = "[REDACTED]"
SECRET_WORD = (r"(?:pass(?!e[ds]\b|ing\b)|pwd|secret|token|credential|api[ _-]?key|access[ _-]?key|private[ _-]?key|account[ _-]?key|signing[ _-]?key"
               r"|encryption[ _-]?key|auth(?!or(?:s|ed)?\b)|cookie|session[ _-]?(?:id|key)?\b|signature|\bsig\b|\bdsn\b|jwt|bearer)[\w.-]{0,60}")
# Not "tests/test_auth.py:": only source files, as `grep -r` prints "secrets/token.txt:" before a secret.
SOURCE_FILES = "py pyi js jsx mjs cjs ts tsx go rs rb java kt swift c cc cpp h hpp cs php sh sql vue svelte".split()
NOT_A_FILE = "(?!:(?:" + "|".join(rf"(?<=\.{ending}:)" for ending in SOURCE_FILES) + "))"
QUOTED = r"\"(?:\\.|[^\"\\]){0,4000}\"[^\s,;}\])]*|'(?:\\.|[^'\\]){0,4000}'[^\s,;}\])]*"
# Colours and other terminal codes, which can stand between a name and its value.
TERMINAL = re.compile(r"\x1b(?:\[[0-?]{0,30}[ -/]{0,5}[@-~]|\][^\x07\x1b\n]{0,500}(?:\x07|\x1b\\))|\x1b")
KEY = re.compile(r"-----[^\n]{0,40}\bKEY|AGE-SECRET-KEY", re.IGNORECASE)
# A whole key, or one cut off by the end of the text.
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)")
# Two lines in a row (or one with literal "\n") that are nothing but a long run of base64.
KEY_BODY = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{60,200}(?:\\r)?(?:\\n|[ \t\r]*\n[^\nA-Za-z0-9+/=]{0,8}(?:\d{1,7}[:\t |-]{1,4})?)[A-Za-z0-9+/=]{60}")

PASSWORD_COMMAND = r"(?:login|sshpass|mysql\w{0,10}|mariadb\w{0,10}|mongo\w{0,10}|redis-cli|ldap\w{0,10}|htpasswd)"

PATTERNS = [(re.compile(pattern), replacement) for pattern, replacement in (
    # Any NAME=value, wherever it stands on its line: the rest of the line may all be the value.
    (r"(?<![A-Za-z0-9_])([A-Z_][A-Z0-9_]{1,80}=)(?!=)[^\n]+", rf"\1{HIDDEN}"),
    # A YAML block: every indented line under its name.
    (rf"(?i)({SECRET_WORD}[\"']{{0,4}}:[ \t]{{0,20}}[|>][+-]?[ \t]{{0,20}}\n)(?:[ \t]{{1,200}}[^\n]*(?:\n|\Z)){{1,200}}", rf"\1 {HIDDEN}\n"),
    # password: x, "client_secret": "x", :password=>"x", Cookie: x
    (rf"(?i)({SECRET_WORD}{NOT_A_FILE}[\\\"']{{0,4}}[ \t]{{0,20}}(?::=|=>|[:=]|\b(?:is|was)\b)\s{{0,20}})(?:{QUOTED}|[^\n]+)", rf"\1{HIDDEN}"),
    # --password x, --api-key=x
    (rf"(?i)(--?[\w-]{{0,30}}{SECRET_WORD}[ \t=]{{1,4}})(?:{QUOTED}|[^\s]+)", rf"\1{HIDDEN}"),
    # ['psql', '--password', 'x'], as Python prints a failed command; -px, -p x and -u name:x in the same form.
    (rf"(?i)([\"']--?[\w-]{{0,30}}{SECRET_WORD}[\"'],\s{{0,4}})(?:{QUOTED})", rf"\1{HIDDEN}"),
    (r"([\"']-p)[^\s\"',]+", rf"\1{HIDDEN}"),
    (rf"(?i)(\b{PASSWORD_COMMAND}\b[^\n]{{0,300}}?[\"']-[paw][\"'],\s{{0,4}})(?:{QUOTED})", rf"\1{HIDDEN}"),
    (r"([\"'](?:-u|--user|--proxy-user)[\"'],\s{0,4}[\"'][^\s:\"']{1,100}:)[^\s\"']+", rf"\1{HIDDEN}"),
    # name: DB_PASSWORD, then value: x; <password>x</password>; login me password x; Invalid password x1
    (rf"(?i)({SECRET_WORD}[\\\"']{{0,4}},?\s{{1,40}}[\\\"']{{0,4}}value[\\\"']{{0,4}}[ \t]{{0,20}}[:=][ \t]{{0,20}})(?:\[REDACTED\]|{QUOTED}|[^\n]+)", rf"\1{HIDDEN}"),
    (rf"(?i)(<[\w:.-]{{0,40}}{SECRET_WORD}(?:\s[^<>]{{0,200}})?>)[^<]{{1,4000}}(?=</)", rf"\1{HIDDEN}"),
    (r"(?i)(\b(?:login|account|machine)\s{1,10}[^\s]{1,200}\s{1,10}password\s{1,10})[^\s]+", rf"\1{HIDDEN}"),
    (rf"(?i)(\b(?:invalid|incorrect|wrong|bad)\s{SECRET_WORD}[ \t]{{1,4}}[\"']?)(?=[^\s]{{0,200}}\d)[^\s\"']{{4,}}", rf"\1{HIDDEN}"),
    # -px anywhere; -p x, -a x, -w x for commands that take a password that way; -u name:x
    (r"((?:^|(?<=\s))-p)[^\s]+", rf"\1{HIDDEN}"),
    (rf"(?i)(\b{PASSWORD_COMMAND}\b[^\n]{{0,300}}?\s-[paw][ \t]{{1,4}})[^\s]+", rf"\1{HIDDEN}"),
    (r"((?:^|(?<=\s))(?:-u|--user|--proxy-user)[ \t=]{0,4}[^\s:]{1,100}:)[^\s]+", rf"\1{HIDDEN}"),
    (r"\b((?:Basic|Digest|Negotiate|NTLM|ApiKey)\s{1,4})(?=[^\s]{0,200}[A-Z0-9=])[A-Za-z0-9+/=._~-]{6,}", rf"\1{HIDDEN}"),
    # URLs: anything before @, every query, and webhook addresses, whose path is the secret.
    (r"(://)[^\s\"'<>]{0,1000}@", rf"\1{HIDDEN}@"),
    (r"(https?://[^\s?\"'<>]{1,1000}\?)[^\s\"'<>]+", rf"\1{HIDDEN}"),
    (r"(?i)(https?://(?:[\w-]{1,60}\.){0,4}(?:hooks\.[\w.-]{1,60}|webhook\.[\w.-]{1,60}|discord(?:app)?\.com/api/webhooks|api\.telegram\.org))/[^\s\"'<>]+", rf"\1/{HIDDEN}"),
    # Web tokens, known prefixes, and long mixed strings that are not a word, path or hash.
    (r"\beyJ[\w-]{5,}(?:\.[\w-]*){0,4}", HIDDEN),
    (r"\b(?:ASIA[0-9A-Z]{12,}|ya29\.[\w-]{10,}|SG\.[\w.-]{16,}|whsec_\w{16,}|shp\w{2}_\w{16,}|dop_v1_\w{16,}|xapp-[\w-]{10,})", HIDDEN),
    (r"(?<![\w+=/.-])(?=[^\s]{0,200}\d)(?=[^\s]{0,200}[a-z])(?=[^\s]{0,200}[A-Z])[A-Za-z0-9+/]{40}(?![\w+=/.-])", HIDDEN),
    (r"(?<![\w+=-])(?=[\w+=-]{0,200}\d)(?=[\w+=-]{0,200}[a-z])(?=[\w+=-]{0,200}[A-Z])[\w+=-]{32,}", HIDDEN),
)]


def key_left_open(text, was_open=False):
    """Whether a private key begun in or before this text has not ended by its end."""
    marks = re.findall(r"-----(BEGIN|END) [A-Z ]{0,40}PRIVATE KEY", text)
    return marks[-1] == "BEGIN" if marks else was_open


def redact_error(text):
    """The start of a tool error without anything that looks like a secret, or "" when it may hold part of a key."""
    text = re.sub("[\ud800-\udfff]", "\ufffd", text)
    text = TERMINAL.sub("", text)
    text = KEY_BLOCK.sub("[KEY REDACTED]", text)
    if KEY.search(text):
        return ""
    # Long runs of blank lines make the ordinary patterns very slow, and carry nothing.
    text = re.sub(r"\s{30,}", lambda run: "\n" if "\n" in run[0] else " ", text[:KEPT_CHARS])
    if KEY_BODY.search(text):
        return ""
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return redact(text)
