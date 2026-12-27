import re


PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"), "[PRIVATE KEY REDACTED]"),
    # [^\S\n] is any space but a newline: with \s, every blank line of a long run would scan the whole run again.
    (re.compile(r"(?m)^((?:\[[^\]\n]+\] )?(?:(?:user|assistant): )?[^\S\n]*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*)[^\n]*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk_live_|sk_test_|rk_live_|rk_test_|glpat-|npm_|pypi-|hf_)[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp_|gho_|ghs_|ghu_|ghr_|github_pat_|amk_|arch1p?_|av2_)[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"((?:api[ _-]?key|secret|password|passwd|token)[\"']?\s*(?::|=|\bis\b|\bwas\b)\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\n&]+)", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(://[^\s/:@]+:)[^\s/@]+(@)"), r"\1[REDACTED]\2"),
]


def redact(text):
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_fragment(text, private_key_open=False):
    beginning = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
    ending = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
    safe = ""
    position = 0
    while True:
        if private_key_open:
            match = ending.search(text, position)
            if not match:
                return redact(safe), True
            position = match.end()
            private_key_open = False
        else:
            match = beginning.search(text, position)
            if not match:
                return redact(safe + text[position:]), False
            safe += text[position:match.start()] + "[PRIVATE KEY REDACTED]"
            position = match.end()
            private_key_open = True
