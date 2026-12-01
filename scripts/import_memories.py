"""One-time import of what the owner's AI apps already remember.

Submits each memory file as a source through the normal capture API
(POST /v1/sources) so the server's redaction filter and extractor handle it:

- Claude Code auto-memory: ~/.claude/projects/*/memory/*.md (MEMORY.md index files skipped)
  plus ~/.claude/CLAUDE.md and ~/.claude/AGENTS.md, as agent ``import:claude-memory``.
- Codex: ~/.codex/memories/**/*.md, readable rows of ~/.codex/memories_1.sqlite,
  plus ~/.codex/AGENTS.md and ~/.codex/CLAUDE.md, as agent ``import:codex-memory``.

Chat transcripts are never read. Files that look like they hold credentials are
skipped. Each source's external_id is derived from its path, so re-running with
the same token returns the existing sources instead of duplicating them. The
server namespaces external IDs by client, so a re-run with a new token should
pass ``--existing`` a JSON list of source external_ids (from the owner's
GET /v1/sources) to skip what is already there.

Usage:
    python scripts/import_memories.py --dry-run
    ARCHIVUM_TOKEN=... python scripts/import_memories.py --url http://host:8474 [--existing ids.json]
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import httpx

CLAUDE_AGENT = "import:claude-memory"
CODEX_AGENT = "import:codex-memory"
MAX_BYTES = 200_000

CREDENTIAL_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:sk_live_|sk_test_|rk_live_|rk_test_|glpat-|npm_|pypi-|hf_)[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp_|gho_|ghs_|ghu_|ghr_|github_pat_|amk_|arch1p?_|av2_)[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{20,}", re.IGNORECASE),
    re.compile(r"://[^\s/:@]+:[^\s/@]+@"),
    # "password: hunter22", "api_key = abc123..." -- a literal value, not a mention of the word.
    re.compile(r"(?i)\b(?:password|passwd|passphrase|secret|api[ _-]?key|access[ _-]?token|token)\b[\"'`]?\s*[:=]\s*[\"'`]?(?=[^\s\"'`]*\d)[^\s\"'`<>]{8,}"),
]


def looks_like_credentials(text):
    return any(pattern.search(text) for pattern in CREDENTIAL_PATTERNS)


def display(path, home):
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return str(path)


def external_id(name):
    key = f"memory-file:{name}"
    return key if len(key) <= 400 else f"memory-file:sha256:{hashlib.sha256(name.encode()).hexdigest()}"


def file_item(agent, label, path, home):
    name = display(path, home)
    item = {"agent": agent, "external_id": external_id(name), "name": name}
    try:
        if path.stat().st_size > MAX_BYTES:
            return {**item, "skip": "too large"}
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        return {**item, "skip": f"unreadable: {type(error).__name__}"}
    return text_item(item, label, text)


def text_item(item, label, text):
    if not text.strip():
        return {**item, "skip": "empty"}
    if looks_like_credentials(text):
        return {**item, "skip": "looks like credentials"}
    header = f"Imported from the owner's {label} ({item['name']}). It records what that assistant learned about the owner and their work.\n\n"
    return {**item, "text": header + text}


def codex_sqlite_items(database, home):
    """Readable memory rows from Codex's memories database, if any exist."""
    if not database.exists():
        return []
    items = []
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            rows = connection.execute("SELECT thread_id, raw_memory FROM stage1_outputs ORDER BY thread_id").fetchall()
        finally:
            connection.close()
    except sqlite3.Error as error:
        name = display(database, home)
        return [{"agent": CODEX_AGENT, "external_id": external_id(name), "name": name, "skip": f"unreadable: {error}"}]
    for thread_id, raw_memory in rows:
        name = f"{display(database, home)}#{thread_id}"
        item = {"agent": CODEX_AGENT, "external_id": external_id(name), "name": name}
        items.append(text_item(item, "Codex memory", raw_memory or ""))
    return items


def collect(home):
    home = Path(home)
    claude, codex = home / ".claude", home / ".codex"
    items = []
    for path in sorted(claude.glob("projects/*/memory/*.md")):
        if path.name != "MEMORY.md":
            items.append(file_item(CLAUDE_AGENT, "Claude Code auto-memory", path, home))
    for name in ("CLAUDE.md", "AGENTS.md"):
        if (claude / name).is_file():
            items.append(file_item(CLAUDE_AGENT, f"Claude Code global instructions file {name}", claude / name, home))
    for path in sorted((codex / "memories").rglob("*.md")) if (codex / "memories").is_dir() else []:
        if path.is_file():
            items.append(file_item(CODEX_AGENT, "Codex memory", path, home))
    items.extend(codex_sqlite_items(codex / "memories_1.sqlite", home))
    for name in ("AGENTS.md", "CLAUDE.md"):
        if (codex / name).is_file():
            items.append(file_item(CODEX_AGENT, f"Codex global instructions file {name}", codex / name, home))
    return items


def submit(items, client, existing=()):
    """Capture each item with an authenticated HTTP client; returns one result row per item."""
    existing = {value.split("/", 1)[-1] for value in existing}
    results = []
    for item in items:
        row = {"name": item["name"], "agent": item["agent"], "external_id": item["external_id"]}
        if "skip" in item:
            results.append({**row, "result": "skipped", "reason": item["skip"]})
            continue
        if item["external_id"] in existing:
            results.append({**row, "result": "already imported"})
            continue
        response = client.post("/v1/sources", json={"agent": item["agent"], "external_id": item["external_id"], "text": item["text"]})
        if response.status_code == 202:
            results.append({**row, "result": "submitted", **response.json()})
        elif response.status_code == 409:
            results.append({**row, "result": "changed since import", "reason": "same path already imported with different content"})
        else:
            results.append({**row, "result": "error", "reason": f"HTTP {response.status_code}"})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--url", default=os.environ.get("ARCHIVUM_URL", ""))
    parser.add_argument("--dry-run", action="store_true", help="list what would be imported and exit")
    parser.add_argument("--existing", help="JSON file listing source external_ids already on the server")
    parser.add_argument("--record", help="write per-item results as JSON to this file")
    args = parser.parse_args(argv)

    items = collect(args.home)
    if args.dry_run:
        for item in items:
            status = f"SKIP ({item['skip']})" if "skip" in item else f"{len(item['text'])} chars"
            print(f"{item['agent']:22} {status:32} {item['name']}")
        counts = {}
        for item in items:
            key = (item["agent"], "skipped" if "skip" in item else "import")
            counts[key] = counts.get(key, 0) + 1
        print("\n" + "\n".join(f"{agent} {kind}: {count}" for (agent, kind), count in sorted(counts.items())))
        return 0

    token = os.environ.get("ARCHIVUM_TOKEN")
    if not args.url or not token:
        parser.error("--url (or ARCHIVUM_URL) and ARCHIVUM_TOKEN are required unless --dry-run")
    existing = json.loads(Path(args.existing).read_text()) if args.existing else []
    with httpx.Client(base_url=args.url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=60) as client:
        results = submit(items, client, existing)
    if args.record:
        Path(args.record).write_text(json.dumps(results, indent=2))
    counts = {}
    for row in results:
        counts[row["result"]] = counts.get(row["result"], 0) + 1
        if row["result"] not in ("submitted", "already imported"):
            print(f"{row['result']}: {row['name']} {row.get('reason', '')}", file=sys.stderr)
    print(json.dumps(counts))
    return 1 if counts.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
