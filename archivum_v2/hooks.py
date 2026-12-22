import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

from .redaction import redact, redact_fragment


def extract_line(line, redact_content=True):
    try:
        record = json.loads(line)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("invalid transcript record; cursor not advanced") from error
    if not isinstance(record, dict):
        raise ValueError("invalid transcript record; cursor not advanced")
    message = record.get("message") if record.get("type") in ("user", "assistant") else None
    if record.get("type") == "response_item" and record.get("payload", {}).get("type") == "message":
        message = record["payload"]
    if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
        return ""
    content = message.get("content", "")
    if isinstance(content, list):
        content = "\n".join(item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text") and isinstance(item.get("text", ""), str))
    if not isinstance(content, str) or not content.strip():
        return ""
    occurred = record.get("timestamp")
    prefix = f"[{occurred}] " if isinstance(occurred, str) else ""
    text = f"{prefix}{message['role']}: {content.strip()}"
    return redact(text) if redact_content else text

# How long the start hook waits for git to name the repository.
REPO_LOOKUP_SECONDS = 1.0


class Spool:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cursors (key TEXT PRIMARY KEY, offset INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS queue_destinations (external_id TEXT PRIMARY KEY, destination TEXT NOT NULL);
            """)
            if "private_key_open" not in {row[1] for row in database.execute("PRAGMA table_info(cursors)")}:
                database.execute("ALTER TABLE cursors ADD COLUMN private_key_open INTEGER NOT NULL DEFAULT 0")
            database.execute("INSERT OR IGNORE INTO settings VALUES ('machine', ?)", (uuid.uuid4().hex,))
        self.path.chmod(0o600)

    def capture(self, agent, session_id, path, destination=None):
        path = Path(path)
        stat = path.stat()
        key = hashlib.sha256(f"{agent}:{session_id}:{path.resolve()}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()
        with sqlite3.connect(self.path, timeout=5) as database:
            database.execute("BEGIN IMMEDIATE")
            machine = database.execute("SELECT value FROM settings WHERE key = 'machine'").fetchone()[0]
            row = database.execute("SELECT offset, private_key_open FROM cursors WHERE key = ?", (key,)).fetchone()
            offset = row[0] if row else 0
            private_key_open = bool(row[1]) if row else False
            if stat.st_size < offset:
                raise ValueError("transcript shrank; cursor not advanced")
            with path.open("rb") as transcript:
                transcript.seek(offset)
                texts = []
                size = 0
                limited = False
                while True:
                    position = transcript.tell()
                    line = transcript.readline(1000001)
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        if len(line) >= 1000001:
                            raise ValueError("transcript record too large; cursor not advanced")
                        transcript.seek(position)
                        break
                    text = extract_line(line, redact_content=False)
                    if text:
                        text, private_key_open = redact_fragment(text, private_key_open)
                        if text:
                            texts.append(text)
                            size += len(text.encode())
                    if size >= 200000:
                        limited = True
                        break
                end = transcript.tell()
            if offset == 0 and end > 0 and not texts:
                raise ValueError("no supported conversation records; cursor not advanced")
            if texts:
                content = "\n\n".join(texts)
                if len(content) > 1000000:
                    raise ValueError("capture chunk too large; cursor not advanced")
                external_id = f"{machine}/{key}/{offset}-{end}"
                database.execute("INSERT OR IGNORE INTO queue VALUES (?, ?, ?)", (external_id, agent, content))
                if destination:
                    database.execute("INSERT OR IGNORE INTO queue_destinations VALUES (?, ?)", (external_id, destination))
            database.execute("INSERT INTO cursors(key, offset, private_key_open) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET offset = excluded.offset, private_key_open = excluded.private_key_open", (key, end, int(private_key_open)))
            return limited and end < stat.st_size

    def pending(self, destination=None, limit=-1):
        """Queued chunks bound to this destination, plus legacy chunks queued without one."""
        with sqlite3.connect(self.path) as database:
            database.row_factory = sqlite3.Row
            return [dict(row) for row in database.execute(
                "SELECT q.external_id, q.agent, q.text FROM queue q LEFT JOIN queue_destinations d ON d.external_id = q.external_id "
                "WHERE d.destination IS NULL OR d.destination = ? ORDER BY q.rowid LIMIT ?",
                (destination, limit),
            )]

    def ack(self, external_id):
        with sqlite3.connect(self.path) as database:
            database.execute("DELETE FROM queue WHERE external_id = ?", (external_id,))
            database.execute("DELETE FROM queue_destinations WHERE external_id = ?", (external_id,))


def send_pending(spool, base_url, token):
    with httpx.Client(timeout=2) as client:
        for item in spool.pending(base_url, limit=5):
            response = client.post(f"{base_url}/v1/sources", headers={"Authorization": f"Bearer {token}"}, json=item)
            response.raise_for_status()
            spool.ack(item["external_id"])


def capture_all(spool, agent, session_id, path, destination=None):
    while spool.capture(agent, session_id, path, destination):
        pass


def git_files(start):
    """(top-level directory, origin URL or None) read from `.git` files, or (None, None).

    A worktree's `.git` is a file naming its git directory, whose `commondir` leads to the
    shared config."""
    for directory in [start.resolve(), *start.resolve().parents]:
        marker = directory / ".git"
        try:
            if marker.is_dir():
                common = marker
            elif marker.is_file():
                gitdir = Path(marker.read_text().split("gitdir:", 1)[1].strip())
                gitdir = gitdir if gitdir.is_absolute() else directory / gitdir
                common_file = gitdir / "commondir"
                common = (gitdir / common_file.read_text().strip()).resolve() if common_file.exists() else gitdir
            else:
                continue
            section, origin = None, None
            for line in (common / "config").read_text().splitlines():
                line = line.strip()
                if line.startswith("["):
                    section = line
                elif section == '[remote "origin"]' and line.split("=", 1)[0].strip() == "url":
                    origin = line.split("=", 1)[1].strip()
            return directory, origin
        except (OSError, IndexError):
            return None, None
    return None, None


def repo_name(cwd):
    """The project a session is in: the origin repository's name, else the git top-level
    directory's name, else None. Worktrees often live in generated directories, so the
    working directory's own name is not used."""
    def git(*args):
        try:
            result = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=0.5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    if not cwd or not Path(cwd).is_dir():
        return None
    # Read the repository's files first: on a loaded machine `git` itself can take a second.
    toplevel, origin = git_files(Path(cwd))
    if toplevel is None:
        origin, top = git("remote", "get-url", "origin"), git("rev-parse", "--show-toplevel")
        toplevel = Path(top) if top else None
    name = re.split(r"[/:]", (origin or "").rstrip("/"))[-1] or (toplevel.name if toplevel else "")
    name = name.removesuffix(".git").lower()
    return name or None


def main():
    operation, agent = sys.argv[1:3]
    event = json.load(sys.stdin)
    base_url = os.environ.get("ARCHIVUM_URL", "").rstrip("/")
    token = os.environ.get("ARCHIVUM_TOKEN", "")
    spool = Spool(Path(os.environ.get("ARCHIVUM_SPOOL", "~/.local/share/archivum-v2/spool.sqlite")).expanduser())
    try:
        if operation == "stop":
            if not event.get("transcript_path") or not event.get("session_id"):
                raise ValueError("missing transcript path or session id")
            capture_all(spool, agent, event["session_id"], event["transcript_path"], base_url or None)
        if not base_url or not token:
            raise ValueError("ARCHIVUM_URL and ARCHIVUM_TOKEN are required")
        if operation == "start":
            # Look the repository up while queued captures upload; wait at most a second for it.
            cwd = event.get("cwd") or ""
            found = []
            lookup = threading.Thread(target=lambda: found.append(repo_name(cwd)), daemon=True)
            lookup.start()
            deadline = time.monotonic() + REPO_LOOKUP_SECONDS
        send_pending(spool, base_url, token)
        if operation == "start":
            params = {"q": Path(cwd).name}
            lookup.join(max(0.0, deadline - time.monotonic()))
            if found and found[0]:
                params["repo"] = found[0]
            response = httpx.get(f"{base_url}/v1/brief", headers={"Authorization": f"Bearer {token}"}, params=params, timeout=2)
            response.raise_for_status()
            print(response.json()["text"])
        else:
            print("{}")
    except (ValueError, OSError, httpx.HTTPError, KeyError) as error:
        print(f"Archivum unavailable: {type(error).__name__}; queued captures remain local.", file=sys.stderr)
        if operation == "stop":
            print("{}")


if __name__ == "__main__":
    main()
