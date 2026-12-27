"""Redaction for vault pages. Captures keep using `redaction.redact`, unchanged.

Pages are written to be shared and hold tables, prose and reusable code. So more credential shapes
are cut here, and an assignment is cut only when its name sounds secret: `max_retries = 5` stays.
Every repeat is bounded, because a page can be 200,000 characters of anything.
"""
import re

from .redaction import PATTERNS

HIDDEN = "[REDACTED]"
# The shared rules, except the one that cuts every assignment whatever its name.
SHARED = [(pattern, replacement) for pattern, replacement in PATTERNS if pattern.sub(replacement, "retries = 5") == "retries = 5"]

# Recognisable without a label.
TOKENS = re.compile(
    r"(?<![\w-])(?:ya29\.[\w-]{10,}|whsec_[\w+/=]{16,}|ASIA[0-9A-Z]{12,}|SG\.[\w-]{10,}\.[\w-]{10,}|shp[a-z]{2}_\w{16,}|dop_v1_\w{16,}|xapp-[\w-]{10,}"
    r"|eyJ[\w-]{5,}\.[\w-]{5,}(?:\.[\w-]*)?|hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/[\w/-]{10,})")
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY BLOCK-----[\s\S]*?(?:-----END [A-Z ]{0,40}PRIVATE KEY BLOCK-----|\Z)")

NAME = (r"(?:(?i:pass(?:word|wd|phrase|code)s?|pwd|secrets?(?:[ _-]?access)?(?:[ _-]?key)?|credentials?|token(?!s)"
        r"|(?:api|access|private|signing|encryption|master|account|auth)[ _-]?key)(?![a-z])|[A-Z0-9]_KEY\b)[\w-]{0,40}")
HINT = re.compile(r"(?i)pass|pwd|secret|credential|token|key")  # every NAME has one; most lines do not
LABEL = NAME + r"(?: for [\w -]{1,40})?[\"'`*]{0,3}[ \t]{0,20}"
VALUES = [(re.compile(pattern), replacement) for pattern, replacement in (
    (rf"({LABEL}(?::=|=>|[:=])[ \t]{{0,20}})[^\n]+", rf"\1{HIDDEN}"),
    (rf"({LABEL}\b(?:is|was)[ \t]{{1,20}})(?=[^\s]{{0,200}}\d)[^\s]+", rf"\1{HIDDEN}"),
    (rf"({LABEL})(?<=[ \t])`[^`\n]+`", rf"\1`{HIDDEN}`"),
)]
# Command lines and headers. A value that is a variable, such as `$PASS`, is not a secret.
FLAGS = [(re.compile(pattern), replacement) for pattern, replacement in (
    (r"""(?i)(?<![\w-])(--(?:[a-z0-9]{1,20}[-_]){0,3}(?:pass(?:word|wd|phrase)?|pwd|secret|token|(?:api|access|private|secret|auth|account|encryption)[-_]?key)"""
     r"""[ \t]{1,20})(?![-$])(?:"(?!\$)[^"\n]+"|'(?!\$)[^'\n]+'|[^\s"'`]+)""", rf"\1{HIDDEN}"),
    # The value holds a capital, digit or `=`, as encoded text does and words do not.
    (r"""((?i:authorization["']?[ \t]{0,20}[:=][ \t]{0,20}["']?basic)[ \t]{1,20})(?=[a-z+/]{0,200}[A-Z0-9=])[\w+/=-]+""", rf"\1{HIDDEN}"),
)]

# Only sshpass's own -p: the command it runs often has one too, for the port.
SSHPASS = re.compile(r"""(\bsshpass[ \t]{1,20}(?:-(?:v|P[ \t]{0,20}[^\s]{1,40})[ \t]{1,20}){0,3}-p[ \t]{0,20})(?:"(?!\$)[^"\n]+"|'(?!\$)[^'\n]+'|(?!\$)[^\s"'`]+)""")


def _command(names, option, before=""):
    """A command to its end, over continued lines (a cut may have taken the `\\`), and what to cut in it: the option's value, after `before`."""
    return re.compile(names + r"(?:[^\\\n]|\\[\s\S]|(?<=REDACTED\])\n(?=[ \t]{1,20}-))*"), [re.compile(rf"(?<!\S)((?:{option})" + value) for value in (
        rf"""(["']){before})(?!\$)(?:(?!\2)[^\n])+""", rf"""{before})(?!\$)[^\s`]+""")]  # quotes included: they may start after the colon


USER = r"""(?:[^\s:"'`]{0,100}|"[^\s:"`]{0,100}"|'[^\s:'`]{0,100}'):"""
CURL = _command(r"\bcurl\b", r"-[a-zA-Z]{0,8}u[ \t]{0,20}|--(?:proxy-)?user[ \t=]{1,20}", USER)
COMMANDS = [
    _command(r"\bhttps?(?=[ \t])", r"-a[ \t]{0,20}|--auth[ \t=]{1,20}", USER),  # HTTPie
    _command(r"\b(?:mysql|mariadb)(?:-?[a-z]{1,10})?\b",
             # Attached: after a space comes the database. Neither a variable nor a container's ports.
             r"""-p(?!"\$\{?\w+\}?"|(?:[\d.]{1,15}:)?\d{1,5}:\d{1,5}(?:/\w{3,4})?(?!\S))"""),
]
NAME_CELL = re.compile(rf"[ \t`*\"']{{0,10}}[\w .-]{{0,40}}{NAME}[ \t`*\"':]{{0,10}}")
CELL_BREAK = re.compile(r"(?<!\\)\|")
RULE_ROW = re.compile(r"(?=[^-\n]*-)[ \t|:-]*")  # looks for the `-` first: with it in the middle, a near miss is slow


def _redact_tables(text):
    """Cut the cell after one that names a secret, and every cell under a heading that does."""
    lines, columns = text.split("\n"), None
    for number, line in enumerate(lines):
        if "|" not in line:
            columns = None
            continue
        if RULE_ROW.fullmatch(line):
            continue
        cells = CELL_BREAK.split(line)
        named = {index for index, cell in enumerate(cells) if len(cell) <= 100 and NAME_CELL.fullmatch(cell)}
        if number + 1 < len(lines) and "-" in lines[number + 1] and RULE_ROW.fullmatch(lines[number + 1]):
            columns = named  # a heading row
            continue
        after = {index + 1 for index in named} if line.lstrip().startswith("|") else set()
        for index, cell in enumerate(cells):  # not over the columns: there may be thousands of them for each short row
            if (index in after or columns and index in columns) and (value := cell.strip()):
                cells[index] = cell.replace(value, HIDDEN)
        lines[number] = "|".join(cells)
    return "\n".join(lines)


def _redact_line(line):
    if HINT.search(line):
        for pattern, replacement in VALUES:
            line = pattern.sub(replacement, line)
    return line


def _redact_commands(text, commands):
    for command, options in commands:
        def cut(match):
            found = match.group()
            for option in options:
                found = option.sub(rf"\1{HIDDEN}", found)
            return found
        text = command.sub(cut, text)
    return text


def _redact_once(text):
    text = TOKENS.sub(HIDDEN, KEY_BLOCK.sub("[PRIVATE KEY REDACTED]", text))
    for pattern, replacement in FLAGS:
        text = pattern.sub(replacement, text)
    text = _redact_commands(text, [CURL])
    if HINT.search(text):
        text = _redact_tables("\n".join(map(_redact_line, text.split("\n"))))
    for pattern, replacement in SHARED:
        text = pattern.sub(replacement, text)
    # Last, so that cutting a command's password never hides a label from the rules above.
    return _redact_commands(SSHPASS.sub(rf"\1{HIDDEN}", text), COMMANDS)


def redact_page(text):
    """The text without what looks like a credential. Repeated until it settles: the sync script and
    the server both run this and compare digests, so redacting redacted text must change nothing."""
    for _ in range(10):
        cut = _redact_once(text)
        if cut == text:
            break
        text = cut
    return text


def holds_token(text):
    """Whether the text holds one of the shapes above that needs no label to be recognised."""
    return bool(TOKENS.search(text) or KEY_BLOCK.search(text))
