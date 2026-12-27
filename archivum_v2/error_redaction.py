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
A_FILE = "(?:" + "|".join(rf"(?<=\.{ending})" for ending in SOURCE_FILES) + ")"
NOT_A_FILE = "(?!:(?:" + "|".join(rf"(?<=\.{ending}:)" for ending in SOURCE_FILES) + "))"
# After "auth.py:3:", what a tool says about the line rather than the line itself.
MESSAGE = (r"(?:\d{1,7}:){0,2}\d{0,7}[ \t-]{0,4}(?:(?:\w{0,60}(?:error|exception|warning)|note)(?::|[ \t]{1,4}\w)"
           r"|[A-Z]{1,3}\d{3,4}[ \t]{1,4}(?![=:]))")
# The whole name of a field, stricter than SECRET_WORD: "tokens" and "pass" are often counts.
SECRET_NAME = (r"(?i:[\w .-]{0,40}?(?:passw(?:or)?d|pwd|passphrase|(?<=_)pass|secret|token|credential|api[ _-]?key|access[ _-]?key|private[ _-]?key)"
               r"(?:[ _-](?:key|value|hash))?)")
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
    # secrets.py:3:KEY = "x", as grep prints it: the file is named for secrets, the line may not be.
    (rf"(?i)({SECRET_WORD}{A_FILE}:(?!:)(?!{MESSAGE})[^\n\"'`=]{{0,1000}}[\"'`=])[^\n]+", rf"\1{HIDDEN}"),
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
    (rf"(?i)(<[\w:.-]{{0,40}}{SECRET_WORD}(?:\s[^<>]{{0,200}})?>)(?:\s{{0,20}}<!\[CDATA\[[\s\S]{{0,4000}}?\]\]>\s{{0,20}}|[^<]{{1,4000}})(?=</)", rf"\1{HIDDEN}"),
    # The same with a comment or another field between, but never on into the next item of a list.
    (rf"((?i:\b(?:name|key))[\\\"']{{0,4}}[ \t]{{0,4}}[:=][ \t]{{0,4}}[\\\"']{{0,4}}{SECRET_NAME}\b(?:(?!\n[ \t]{{0,40}}-[ \t])[^{{}}]){{1,300}}?"
     rf"\b(?i:value)[\\\"']{{0,4}}[ \t]{{0,20}}[:=][ \t]{{0,20}})(?:\[REDACTED\]|{QUOTED}|[^\n]+)", rf"\1{HIDDEN}"),
    # ["password", "x1"], but not a list of field names; Incorrect password for bob: x1
    (rf"([\[(]\s{{0,20}}([\"']){SECRET_NAME}\2\s{{0,4}},\s{{0,20}})(?![\"'][A-Z]?[a-z_ ]{{0,60}}[\"'])(?:{QUOTED})(?=\s{{0,20}}[\])])", rf"\1{HIDDEN}"),
    (rf"((?i:\b(?:invalid|incorrect|wrong|bad))[ \t]{SECRET_NAME}[ \t]for[ \t][^\n:]{{1,100}}:[ \t]{{1,4}})(?=[^\s]{{0,200}}\d)[^\s]+(?=[ \t]{{0,20}}(?:\n|\Z))", rf"\1{HIDDEN}"),
    # host:5432:database:user:x, as in .pgpass; pin: 1234
    (r"((?<![\w.*-])(?:[\w.-]{1,100}|\*):(?:\d{4,5}|\*):(?:[A-Za-z_][\w.-]{0,60}|\*):(?:[A-Za-z_][\w.@-]{0,60}|\*):)[^\s]+", rf"\1{HIDDEN}"),
    (r"(?i)(\bpin[\\\"']{0,4}[ \t]{0,4}[:=][ \t]{0,4}[\\\"']{0,4})\d{4,12}(?![\w.])", rf"\1{HIDDEN}"),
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


NAME_CELL = re.compile(r"[\"']?[\w .-]{0,60}[\"']?")
SECRET_CELL = re.compile(rf"[\"']?{SECRET_NAME}[\"']?")
TABLE_RULE = re.compile(r"[-+|=: \t]*[-=][-+|=: \t]*")


def hide_columns(text):
    """Hide the values under a secret's name in a table or CSV, and beside one in a two-column table."""
    lines, table = text.split("\n"), None

    def hidden(cell):
        value = cell.strip()
        return cell.replace(value, HIDDEN) if value else cell

    for number, line in enumerate(lines):
        if TABLE_RULE.fullmatch(line):
            continue
        if table and table[0] in line:
            mark, columns, count = table
            cells = line.split(mark)
            if len(cells) == count:
                cells = [hidden(cell) if at in columns else cell for at, cell in enumerate(cells)]
            elif len(cells) > columns[0]:  # a value holds the separator itself
                cells[columns[0]:] = [HIDDEN]
            lines[number] = mark.join(cells)
            continue
        table = None
        for mark in "|\t,;":
            cells = line.split(mark)
            if not 2 <= len(cells) <= 100:
                continue
            columns = [at for at, cell in enumerate(cells) if SECRET_CELL.fullmatch(cell.strip())]
            if not columns:
                continue
            filled = [at for at, cell in enumerate(cells) if cell.strip()]
            ruled = number + 1 < len(lines) and TABLE_RULE.fullmatch(lines[number + 1])
            if mark in "|\t" and len(filled) == 2 and columns[0] == filled[0] and not ruled:
                cells[filled[1]] = hidden(cells[filled[1]])
                lines[number] = mark.join(cells)
            elif all(NAME_CELL.fullmatch(cell.strip()) for cell in cells):
                table = mark, columns, len(cells)
            break
    return "\n".join(lines)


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
    text = hide_columns(text)
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return redact(text)
