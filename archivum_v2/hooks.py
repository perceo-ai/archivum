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
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .redaction import redact, redact_fragment
from .repos import canonical_repo


def readable(line):
    """The line itself, or with any bytes that are not UTF-8 replaced."""
    try:
        line.decode()
        return line
    except UnicodeDecodeError:
        return line.decode(errors="replace").encode()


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
    # JSON may hold half of a character pair, which can be neither stored nor sent.
    text = re.sub("[\ud800-\udfff]", "\ufffd", f"{prefix}{message['role']}: {content.strip()}")
    return redact(text) if redact_content else text


# Larger records hold pasted images or whole files: only their text is of use.
RECORD_BYTES = 1000000
HELD_BYTES = 64000000  # a record beyond this is passed without being read
MAX_TEXT = 1000000  # characters the server takes in one source
CUT = " …[cut]"
# Encoded data: one long run, or many full lines of it.
# A run stops at five dashes and may follow them: they mark where a private key begins and ends.
DATA_RUN = re.compile(r"(?:data:[\w.+/-]+;base64,)?(?:(?<![A-Za-z0-9+/_=-])|(?<=-----))"
                      r"(?=(?:(?!-----)[A-Za-z0-9+/_=-]){1000})(?:[A-Za-z0-9+/_=]++|-(?!----))++")
DATA_LINES = re.compile(r"(?:data:[\w.+/-]+;base64,\s*)?(?<![A-Za-z0-9+/=])(?:[A-Za-z0-9+/]{60,200}={0,2}\r?\n){10,}(?:[A-Za-z0-9+/]+={0,2})?")


def read_record(transcript):
    """(record, whether it is oversized). An empty record that is oversized was too large to hold;
    one without its line end is still being written."""
    line = transcript.readline(RECORD_BYTES + 1)
    if line.endswith(b"\n") or len(line) <= RECORD_BYTES:
        return line, False
    line += transcript.readline(HELD_BYTES - RECORD_BYTES)
    if not line.endswith(b"\n") and len(line) > HELD_BYTES:
        while part := transcript.readline(RECORD_BYTES):
            if part.endswith(b"\n"):
                return b"", True
        return b"unfinished", True
    return line, True


def key_open_after(line, private_key_open):
    """Whether a private key is open after a record that is not kept, so that the rest of one is not taken for text."""
    text = line.decode(errors="replace")
    begins, ends = (max((match.end() for match in re.finditer(rf"-----{word} [A-Z ]*PRIVATE KEY-----", text)), default=-1) for word in ("BEGIN", "END"))
    return private_key_open if begins == ends else begins > ends


def without_data(line):
    """An oversized record without images and other encoded data."""
    def cleaned(value):
        if isinstance(value, str):
            return DATA_LINES.sub("[data removed]\n", DATA_RUN.sub("[data removed]", value))
        if isinstance(value, list):
            return [cleaned(item) for item in value]
        return {key: cleaned(item) for key, item in value.items()} if isinstance(value, dict) else value
    return json.dumps(cleaned(json.loads(line))).encode()


# How long the start hook waits for git to name the repository.
REPO_LOOKUP_SECONDS = 1.0
DEFAULT_SCOPE = "private:owner"


def require_capture_scope(scope_id):
    if scope_id != "company" and not scope_id.startswith("private:"):
        raise ValueError("scope_id must be company or private:<user_id>")
    return scope_id


class Spool:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cursors (
                    key TEXT PRIMARY KEY, offset INTEGER NOT NULL,
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    destination TEXT, session_id TEXT,
                    private_key_open INTEGER NOT NULL DEFAULT 0,
                    private_paused_open INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS company_queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS queue_metadata (
                    external_id TEXT PRIMARY KEY REFERENCES queue(external_id) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    project_id TEXT, repo_id TEXT, client_id TEXT, session_id TEXT,
                    branch TEXT, kind TEXT NOT NULL DEFAULT 'session'
                );
                CREATE TABLE IF NOT EXISTS queue_destinations (external_id TEXT PRIMARY KEY, destination TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS queue_chunks (external_id TEXT PRIMARY KEY, chunks TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS search_sessions (
                    agent TEXT NOT NULL, session_id TEXT NOT NULL, scope_id TEXT NOT NULL, since TEXT,
                    PRIMARY KEY (agent, session_id, scope_id)
                );
                CREATE TABLE IF NOT EXISTS paused_sessions (
                    key TEXT PRIMARY KEY, offset INTEGER NOT NULL,
                    scope_id TEXT NOT NULL DEFAULT 'private:owner',
                    destination TEXT, session_id TEXT
                );
                CREATE TABLE IF NOT EXISTS progress (key TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL, warned_at REAL);
                CREATE TABLE IF NOT EXISTS delivery (scope_id TEXT PRIMARY KEY, failing_since REAL NOT NULL, warned_at REAL);
            """)
            queue_columns = [row[1] for row in database.execute("PRAGMA table_info(queue)")]
            if len(queue_columns) > 3:
                database.execute("ALTER TABLE queue RENAME TO queue_old")
                database.execute("CREATE TABLE queue (external_id TEXT PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL)")
                database.execute("INSERT OR IGNORE INTO queue(external_id, agent, text) SELECT external_id, agent, text FROM queue_old")
                database.execute("""
                    INSERT OR IGNORE INTO queue_metadata(external_id, scope_id, project_id, repo_id, client_id, session_id, branch, kind)
                    SELECT external_id, scope_id, project_id, repo_id, client_id, session_id, branch, kind FROM queue_old
                """)
                database.execute("DROP TABLE queue_old")
            for table, additions in {
                "cursors": (
                    ("scope_id", "TEXT NOT NULL DEFAULT 'private:owner'"),
                    ("destination", "TEXT"),
                    ("session_id", "TEXT"),
                    ("private_key_open", "INTEGER NOT NULL DEFAULT 0"),
                    ("private_paused_open", "INTEGER NOT NULL DEFAULT 0"),
                ),
            }.items():
                columns = {row[1] for row in database.execute(f"PRAGMA table_info({table})")}
                for name, kind in additions:
                    if name not in columns:
                        database.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            database.execute("""
                INSERT OR IGNORE INTO company_queue(external_id, agent, text)
                SELECT q.external_id, q.agent, q.text
                FROM queue q JOIN queue_metadata m ON m.external_id = q.external_id
                WHERE m.scope_id = 'company'
            """)
            database.execute("""
                DELETE FROM queue
                WHERE external_id IN (SELECT external_id FROM queue_metadata WHERE scope_id = 'company')
            """)
            database.execute("INSERT OR IGNORE INTO settings VALUES ('machine', ?)", (uuid.uuid4().hex,))
        self.path.chmod(0o600)

    @staticmethod
    def _session_key(agent, session_id, path):
        return hashlib.sha256(f"{agent}:{session_id}:{Path(path).resolve()}".encode()).hexdigest()

    @staticmethod
    def _cursor_key(agent, session_id, path):
        path = Path(path)
        stat = path.stat()
        key = hashlib.sha256(f"{agent}:{session_id}:{path.resolve()}:{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()
        return key, stat

    @staticmethod
    def _remember_pause(database, session_key, offset, scope_id, destination, session_id):
        database.execute(
            "INSERT INTO paused_sessions(key, offset, scope_id, destination, session_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET offset = excluded.offset, scope_id = excluded.scope_id, "
            "destination = excluded.destination, session_id = excluded.session_id",
            (session_key, offset, scope_id, destination, session_id),
        )

    @staticmethod
    def _forget_pause(database, session_key):
        database.execute("DELETE FROM paused_sessions WHERE key = ?", (session_key,))

    def mark_session(
        self,
        agent,
        session_id,
        path,
        destination=None,
        *,
        scope_id=DEFAULT_SCOPE,
        project_id=None,
        repo_id=None,
        credential_id=None,
        branch=None,
        company_enabled=False,
        paused=False,
    ):
        scope_id = require_capture_scope(scope_id)
        if scope_id == "company" and (not destination or not project_id or not repo_id or not credential_id):
            raise ValueError("company capture requires destination, project, repo and credential policy")
        if scope_id == "company" and not company_enabled:
            raise ValueError("company capture is disabled")
        session_key = self._session_key(agent, session_id, path)
        try:
            key, stat = self._cursor_key(agent, session_id, path)
        except OSError:
            if (scope_id == DEFAULT_SCOPE and paused) or scope_id == "company":
                with sqlite3.connect(self.path, timeout=5) as database:
                    database.execute("BEGIN IMMEDIATE")
                    self._remember_pause(database, session_key, 0, scope_id, destination, session_id)
                return
            raise
        with sqlite3.connect(self.path, timeout=5) as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT scope_id, destination, session_id, private_paused_open FROM cursors WHERE key = ?",
                (key,),
            ).fetchone()
            paused_row = database.execute("SELECT offset FROM paused_sessions WHERE key = ?", (session_key,)).fetchone()
            if scope_id == DEFAULT_SCOPE:
                if row and row[0] != DEFAULT_SCOPE:
                    raise ValueError("session scope changed; cursor not advanced")
                if paused:
                    self._remember_pause(database, session_key, stat.st_size, scope_id, destination, session_id)
                if paused or (row and row[3]) or paused_row:
                    database.execute(
                        "INSERT INTO cursors(key, offset, scope_id, destination, session_id, private_key_open, private_paused_open) "
                        "VALUES (?, ?, ?, ?, ?, 0, ?) "
                        "ON CONFLICT(key) DO UPDATE SET offset = excluded.offset, scope_id = excluded.scope_id, "
                        "destination = excluded.destination, session_id = excluded.session_id, private_key_open = 0, "
                        "private_paused_open = excluded.private_paused_open",
                        (key, stat.st_size, scope_id, destination, session_id, int(paused)),
                    )
                    if not paused:
                        self._forget_pause(database, session_key)
                return
            if row and (row[0] != scope_id or row[1] != destination or row[2] != session_id):
                raise ValueError("session scope changed; cursor not advanced")
            database.execute(
                "INSERT INTO cursors(key, offset, scope_id, destination, session_id, private_key_open, private_paused_open) "
                "VALUES (?, ?, ?, ?, ?, 0, 0) "
                "ON CONFLICT(key) DO UPDATE SET offset = excluded.offset, scope_id = excluded.scope_id, "
                "destination = excluded.destination, session_id = excluded.session_id, private_paused_open = 0",
                (key, stat.st_size, scope_id, destination, session_id),
            )

    def mark_searchable(self, agent, session_id, scope_id, on):
        """Record whether a session's text may become searchable, and since when.

        Turning it on again after a pause starts from now, so nothing said meanwhile is picked up.
        """
        with sqlite3.connect(self.path, timeout=5) as database:
            if on:
                database.execute(
                    "INSERT INTO search_sessions(agent, session_id, scope_id, since) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(agent, session_id, scope_id) DO UPDATE SET since = COALESCE(since, excluded.since)",
                    (agent, session_id, scope_id, datetime.now(timezone.utc).isoformat()))
            else:
                database.execute("UPDATE search_sessions SET since = NULL WHERE agent = ? AND session_id = ?", (agent, session_id))

    def capture(
        self,
        agent,
        session_id,
        path,
        destination=None,
        *,
        scope_id=DEFAULT_SCOPE,
        project_id=None,
        repo_id=None,
        credential_id=None,
        branch=None,
        kind="session",
        enabled=True,
        company_enabled=False,
        search=False,
    ):
        scope_id = require_capture_scope(scope_id)
        if kind not in ("session", "manual", "page"):
            raise ValueError("source kind must be session, manual or page")
        if scope_id == "company" and (not destination or not project_id or not repo_id or not credential_id):
            raise ValueError("company capture requires destination, project, repo and credential policy")
        if scope_id == "company" and not company_enabled:
            raise ValueError("company capture is disabled")
        path = Path(path)
        session_key = self._session_key(agent, session_id, path)
        key, stat = self._cursor_key(agent, session_id, path)
        with sqlite3.connect(self.path, timeout=5) as database:
            database.execute("BEGIN IMMEDIATE")
            machine = database.execute("SELECT value FROM settings WHERE key = 'machine'").fetchone()[0]
            row = database.execute(
                "SELECT offset, private_key_open, scope_id, destination, session_id FROM cursors WHERE key = ?",
                (key,),
            ).fetchone()
            paused_row = database.execute("SELECT offset, scope_id, destination, session_id FROM paused_sessions WHERE key = ?", (session_key,)).fetchone()
            if scope_id == "company" and row is None and not paused_row:
                raise ValueError("company capture requires start marker; cursor not advanced")
            if scope_id == "company" and paused_row and (paused_row[1] != scope_id or paused_row[2] != destination or paused_row[3] != session_id):
                raise ValueError("session scope changed; cursor not advanced")
            offset = row[0] if row else paused_row[0] if paused_row else 0
            private_key_open = bool(row[1]) if row else False
            if scope_id == DEFAULT_SCOPE and paused_row and row is None:
                offset = max(offset, paused_row[0])
            if row and row[2] != scope_id:
                raise ValueError("session scope changed; cursor not advanced")
            if scope_id == "company" and row and (row[3] != destination or row[4] != session_id):
                raise ValueError("session scope changed; cursor not advanced")
            if stat.st_size < offset:
                raise ValueError("transcript shrank; cursor not advanced")
            # Text written before this was written during a pause, even if a paused Stop did not get to read it all.
            paused_until = paused_row[0] if paused_row and scope_id == DEFAULT_SCOPE else 0
            collector = None
            if search:  # imported only when used, so ordinary capture depends on nothing new
                from .session_chunks import Collector
                collector = Collector(database, agent, session_id, scope_id)
            with path.open("rb") as transcript:
                transcript.seek(offset)
                texts = []
                size = length = 0
                limited = passed = False
                unreadable = 0
                step_ends = time.monotonic() + STEP_SECONDS
                while True:
                    position = transcript.tell()
                    line, oversized = read_record(transcript)
                    if not line and not oversized:
                        break
                    if line and not line.endswith(b"\n"):
                        transcript.seek(position)
                        break
                    passed = passed or oversized
                    line = readable(line)
                    try:
                        line = without_data(line) if oversized else line
                        text = extract_line(line, redact_content=False)
                    except Exception:  # its line is complete, so it stays unreadable: it must not hold up the rest
                        unreadable += 1
                        private_key_open = key_open_after(line, private_key_open)
                        line, text = b"{}", ""
                    key_open = private_key_open
                    if text:
                        text, key_open = redact_fragment(text, private_key_open)
                        if position < paused_until:
                            text = ""
                        if len(text) > MAX_TEXT:
                            text = text[:MAX_TEXT - len(CUT)] + CUT
                        if texts and length + 2 * len(texts) + len(text) > MAX_TEXT:  # it goes with the next step
                            transcript.seek(position)
                            limited = True
                            break
                        if text:
                            texts.append(text)
                            size += len(text.encode())
                            length += len(text)
                    private_key_open = key_open
                    if collector and position >= paused_until:
                        collector.add(line, text, private_key_open)
                    if size >= 200000 or time.monotonic() >= step_ends:
                        limited = True
                        break
                end = transcript.tell()
            if offset == 0 and end > 0 and not texts and not limited and not passed and not paused_until:
                raise ValueError("no supported conversation records; cursor not advanced")
            if texts and enabled:
                content = "\n\n".join(texts)
                if len(content) > MAX_TEXT:
                    raise ValueError("capture chunk too large; cursor not advanced")
                external_id = f"{machine}/{key}/{offset}-{end}"
                queue_table = "company_queue" if scope_id == "company" else "queue"
                database.execute(
                    f"INSERT OR IGNORE INTO {queue_table}(external_id, agent, text) VALUES (?, ?, ?)",
                    (external_id, agent, content),
                )
                database.execute(
                    "INSERT OR IGNORE INTO queue_metadata(external_id, scope_id, project_id, repo_id, client_id, session_id, branch, kind) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (external_id, scope_id, project_id, repo_id, credential_id, session_id, branch, kind),
                )
                if collector:
                    collector.store(database, external_id)
                if destination:
                    database.execute("INSERT OR IGNORE INTO queue_destinations VALUES (?, ?)", (external_id, destination))
            if scope_id == DEFAULT_SCOPE and not enabled:
                self._remember_pause(database, session_key, max(end, stat.st_size), scope_id, destination, session_id)
                pause_open = 1
            else:
                if end >= paused_until:
                    self._forget_pause(database, session_key)
                pause_open = 0
            database.execute(
                "INSERT INTO cursors(key, offset, scope_id, destination, session_id, private_key_open, private_paused_open) VALUES (?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(key) DO UPDATE SET offset = excluded.offset, scope_id = excluded.scope_id, destination = excluded.destination, "
                "session_id = excluded.session_id, private_key_open = excluded.private_key_open, private_paused_open = 0",
                (key, end, scope_id, destination, session_id, int(private_key_open)),
            )
            if pause_open:
                database.execute("UPDATE cursors SET private_paused_open = 1 WHERE key = ?", (key,))
            if unreadable:
                print(f"Archivum: passed {unreadable} unreadable transcript record{'s' if unreadable != 1 else ''} between bytes {offset} and {end}.", file=sys.stderr)
            return limited and end < stat.st_size

    def unmoved(self, agent, session_id, path):
        """Before a capture: the position, if the previous Stop already left text unread there or it is past the
        transcript's end. Else None."""
        key, stat = self._cursor_key(agent, session_id, path)
        with sqlite3.connect(self.path, timeout=5) as database:
            offset = (database.execute("SELECT offset FROM cursors WHERE key = ?", (key,)).fetchone() or (0,))[0]
            before = database.execute("SELECT offset, size FROM progress WHERE key = ?", (key,)).fetchone()
            database.execute(
                "INSERT INTO progress(key, offset, size) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET size = excluded.size, "
                "warned_at = CASE WHEN offset = excluded.offset THEN warned_at END, offset = excluded.offset",
                (key, offset, stat.st_size))
        return offset if stat.st_size < offset or (before and before[0] == offset < before[1]) else None

    def stall_warning(self, agent, session_id, path, unmoved):
        """What to show after a capture that again did not get past `unmoved`, at most hourly. Else an empty string."""
        if unmoved is None:
            return ""
        key, stat = self._cursor_key(agent, session_id, path)
        with sqlite3.connect(self.path, timeout=5) as database:
            offset = (database.execute("SELECT offset FROM cursors WHERE key = ?", (key,)).fetchone() or (0,))[0]
            warned = database.execute("SELECT warned_at FROM progress WHERE key = ?", (key,)).fetchone()[0]
            if offset != unmoved or (warned is not None and wall_clock() - warned < WARN_AGAIN_SECONDS):
                return ""
            database.execute("UPDATE progress SET warned_at = ? WHERE key = ?", (wall_clock(), key))
        if stat.st_size < offset:
            return "Archivum: this conversation is not being saved any more, because its transcript became shorter than the part already saved."
        return (f"Archivum: this conversation is not being saved any more. Its last {(stat.st_size - offset) // 1024 + 1} KB are only on "
                "this machine, because something in the transcript cannot be read.")

    def pending(self, destination=None, limit=-1, scope_id=DEFAULT_SCOPE, credential_id=None):
        """Queued chunks bound to this destination.

        Private replay may include legacy destination-less chunks. Company replay requires an
        explicit company queue row, matching destination and matching credential so old private
        rows or another company user's rows cannot be uploaded with a company credential.
        """
        scope_id = require_capture_scope(scope_id)
        if scope_id == "company":
            queue_table = "company_queue"
            where = "d.destination = ? AND COALESCE(m.scope_id, 'private:owner') = ? AND m.client_id = ?"
            values = (destination, scope_id, credential_id, limit)
        else:
            queue_table = "queue"
            where = "(d.destination IS NULL OR d.destination = ?) AND COALESCE(m.scope_id, 'private:owner') = ?"
            values = (destination, scope_id, limit)
        with sqlite3.connect(self.path) as database:
            database.row_factory = sqlite3.Row
            rows = [dict(row) for row in database.execute(
                "SELECT q.external_id, q.agent, q.text, COALESCE(m.scope_id, 'private:owner') AS scope_id, "
                "m.project_id, m.repo_id, m.client_id, m.session_id, m.branch, COALESCE(m.kind, 'session') AS kind, c.chunks "
                f"FROM {queue_table} q LEFT JOIN queue_destinations d ON d.external_id = q.external_id "
                "LEFT JOIN queue_metadata m ON m.external_id = q.external_id "
                "LEFT JOIN queue_chunks c ON c.external_id = q.external_id "
                f"WHERE {where} ORDER BY q.rowid LIMIT ?",
                values,
            )]
        for row in rows:
            chunks = row.pop("chunks")
            if chunks:
                row["chunks"] = json.loads(chunks)
        return rows

    def waiting(self, scope_id=DEFAULT_SCOPE):
        table = "company_queue" if scope_id == "company" else "queue"
        with sqlite3.connect(self.path) as database:
            return database.execute(
                f"SELECT COUNT(*) FROM {table} q LEFT JOIN queue_metadata m ON m.external_id = q.external_id "
                "WHERE COALESCE(m.scope_id, 'private:owner') = ?", (scope_id,)).fetchone()[0]

    def should_warn(self, scope_id, failing, at_once, new_session):
        """Remember since when uploads fail, and say whether to show it now rather than after every turn."""
        now = wall_clock()
        with sqlite3.connect(self.path) as database:
            if not failing:
                database.execute("DELETE FROM delivery WHERE scope_id = ?", (scope_id,))
                return False
            database.execute("INSERT OR IGNORE INTO delivery(scope_id, failing_since) VALUES (?, ?)", (scope_id, now))
            since, warned = database.execute("SELECT failing_since, warned_at FROM delivery WHERE scope_id = ?", (scope_id,)).fetchone()
            if not at_once and now - since < WARN_AFTER_SECONDS:
                return False
            if not new_session and warned is not None and now - warned < WARN_AGAIN_SECONDS:
                return False
            database.execute("UPDATE delivery SET warned_at = ? WHERE scope_id = ?", (now, scope_id))
            return True

    def ack(self, external_id):
        with sqlite3.connect(self.path) as database:
            database.execute("DELETE FROM queue WHERE external_id = ?", (external_id,))
            database.execute("DELETE FROM company_queue WHERE external_id = ?", (external_id,))
            database.execute("DELETE FROM queue_metadata WHERE external_id = ?", (external_id,))
            database.execute("DELETE FROM queue_destinations WHERE external_id = ?", (external_id,))
            # Also clears chunks whose queue row an older hook version acknowledged.
            database.execute("DELETE FROM queue_chunks WHERE external_id NOT IN (SELECT external_id FROM queue UNION ALL SELECT external_id FROM company_queue)")


def send_pending(spool, base_url, token, scope_id=DEFAULT_SCOPE, credential_id=None, deadline=None):
    """Upload up to five waiting pieces; after `deadline` no further one is started."""
    with httpx.Client(timeout=2) as client:
        for item in spool.pending(base_url, limit=5, scope_id=scope_id, credential_id=credential_id):
            if deadline is not None and time.monotonic() >= deadline:
                return
            response = client.post(f"{base_url}/v1/sources", headers={"Authorization": f"Bearer {token}"}, json=item)
            response.raise_for_status()
            spool.ack(item["external_id"])


# An outage is ordinary on a laptop; one this long is shown. What cannot pass by itself is shown at once.
WARN_AFTER_SECONDS = 3600
WARN_AGAIN_SECONDS = 3600


def wall_clock():
    return time.time()


def delivery_warning(spool, scope_id, base_url, error, new_session):
    """What to show the person when captures only pile up on this machine, else an empty string.

    `error` is why nothing could be sent, or None if sending worked."""
    try:
        waiting = spool.waiting(scope_id)
        at_once, status = True, error.response.status_code if isinstance(error, httpx.HTTPStatusError) else 0
        if isinstance(error, ValueError):
            reason = "the server address or token is missing. Run the Archivum hook installer again with ARCHIVUM_URL and ARCHIVUM_TOKEN set"
        elif status in (401, 403):
            reason = f"the server refuses this machine's token (HTTP {status}). It may have been revoked"
        elif 400 <= status < 500:
            reason = f"the server refuses the first one, which holds up the rest (HTTP {status})"
        elif error:
            reason, at_once = f"the server answers with an error (HTTP {status})" if status else "the server cannot be reached", False
        else:  # sending works; a few left over go with the next turns, unless they belong to another address
            reason, at_once = "they were saved for another server address", False
            waiting = 0 if spool.pending(base_url, limit=1, scope_id=scope_id) or scope_id == "company" else waiting
        if not spool.should_warn(scope_id, waiting > 0, at_once, new_session):
            return ""
        return f"Archivum: {waiting} saved piece{'s' if waiting != 1 else ''} of conversation still on this machine, not on the server: {reason}."
    except sqlite3.Error:  # a warning must never get in the way of capture or the brief
        return ""


# Claude Code was seen to write its last reply up to 0.13 s after the Stop hook starts.
REPLY_WAIT_SECONDS = 0.5
REPLY_TAIL_BYTES = 262144


def wait_for_reply(path, reply):
    """Wait briefly for the reply Claude Code says it gave, if it is not the transcript's last message yet.

    Without it, capture takes what is there and leaves its cursor before the reply, for the next Stop."""
    expected = " ".join(reply.split()) if isinstance(reply, str) else ""
    deadline = time.monotonic() + REPLY_WAIT_SECONDS
    while expected and not expected.endswith(last_reply(path) or "\0") and time.monotonic() < deadline:
        time.sleep(0.02)


def last_reply(path):
    """The transcript's last message if the agent wrote it, else None."""
    try:
        with open(path, "rb") as transcript:
            transcript.seek(max(0, os.fstat(transcript.fileno()).st_size - REPLY_TAIL_BYTES))
            lines = transcript.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            text = extract_line(line, redact_content=False)
        except (ValueError, AttributeError):  # cut off, still being written, or not a message
            continue
        if text:
            speaker, _, said = re.sub(r"^\[[^\]\n]*\] ", "", text).partition(": ")
            return " ".join(said.split()) if speaker == "assistant" else None
    return None


# Agents stop a hook after 15 seconds. A long backlog is taken in short steps, each saved on its own and
# leaving the spool free for other sessions in between; what is left over goes with the next Stop.
STEP_SECONDS = 1.0
CAPTURE_SECONDS = 5.0
STOP_SENDING_SECONDS = 9.0


def capture_all(spool, agent, session_id, path, destination=None, **policy):
    # Nothing is kept of a pause, but all of it has to be passed.
    deadline = time.monotonic() + CAPTURE_SECONDS if policy.get("enabled", True) else float("inf")
    while spool.capture(agent, session_id, path, destination, **policy) and time.monotonic() < deadline:
        pass


def unwritable(error):
    """What to show when nothing can be saved on this machine, e.g. on a full disk, or an empty string."""
    if isinstance(error, sqlite3.Error) and "locked" not in str(error):
        return "Archivum: conversations cannot be saved on this machine: its spool cannot be written. The disk may be full."
    return ""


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


def repo_remote(cwd):
    """Canonical remote for a checkout, or None when the checkout cannot be verified."""
    def git(*args):
        try:
            result = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=0.5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    if not cwd or not Path(cwd).is_dir():
        return None
    _toplevel, origin = git_files(Path(cwd))
    if origin is None:
        origin = git("remote", "get-url", "origin")
    return canonical_repo(origin) or None


def run_company(operation, agent, event, scope_id, spool_path):
    """Handle a company session's hook, or a turn start, which private capture does not use.

    Private capture is not touched here; it only ends company sharing for a session it shares."""
    from . import company_hook  # imports this module

    if scope_id == "company":
        try:
            company_hook.run(operation, agent, event, os.environ, spool_path)
        except Exception as error:
            print(f"Archivum unavailable: {type(error).__name__}; company text is never queued.", file=sys.stderr)
            if operation == "stop":
                print("{}")
        return True
    with suppress(Exception):
        company_hook.end_session(spool_path, agent, event)
    return operation == "prompt"


def main():
    started = time.monotonic()
    operation, agent = sys.argv[1:3]
    event = json.load(sys.stdin)
    base_url = os.environ.get("ARCHIVUM_URL", "").rstrip("/")
    token = os.environ.get("ARCHIVUM_TOKEN", "")
    scope_id = os.environ.get("ARCHIVUM_SCOPE", DEFAULT_SCOPE)
    paused = os.environ.get("ARCHIVUM_OFF") == "1"
    spool_path = Path(os.environ.get("ARCHIVUM_SPOOL", "~/.local/share/archivum-v2/spool.sqlite")).expanduser()
    if run_company(operation, agent, event, scope_id, spool_path):
        return
    try:
        spool = Spool(spool_path)
    except sqlite3.Error as error:
        if operation != "stop":
            raise
        print(f"Archivum unavailable: {type(error).__name__}", file=sys.stderr)
        print(json.dumps({"systemMessage": unwritable(error)} if unwritable(error) else {}))
        return
    search = os.environ.get("ARCHIVUM_SESSION_SEARCH") == "1"
    warning = stalled = ""
    policy = {
        "scope_id": scope_id,
        "project_id": os.environ.get("ARCHIVUM_PROJECT_ID") or None,
        "repo_id": os.environ.get("ARCHIVUM_REPO_ID") or None,
        "credential_id": os.environ.get("ARCHIVUM_CLIENT_ID") or None,
        "branch": os.environ.get("ARCHIVUM_BRANCH") or None,
    }
    try:
        if event.get("session_id") and (operation == "start" or paused or not search):
            try:
                spool.mark_searchable(agent, event["session_id"], scope_id, search and not paused)
            except sqlite3.Error:
                search = False  # never let search get in the way of capture or the brief
        if operation == "start" and event.get("transcript_path") and event.get("session_id"):
            if scope_id == DEFAULT_SCOPE:
                try:
                    spool.mark_session(
                        agent,
                        event["session_id"],
                        event["transcript_path"],
                        base_url or None,
                        **policy,
                        paused=paused,
                    )
                except (ValueError, OSError, sqlite3.Error):
                    pass
        if operation == "stop" and agent == "claude" and scope_id == DEFAULT_SCOPE and not paused and event.get("transcript_path"):
            wait_for_reply(event["transcript_path"], event.get("last_assistant_message"))
        if operation == "stop":
            if not event.get("transcript_path") or not event.get("session_id"):
                raise ValueError("missing transcript path or session id")
            if search and scope_id == DEFAULT_SCOPE:
                from .session_chunks import git_branch, repo_identity
                cwd = event.get("cwd") or ""
                policy["repo_id"] = policy["repo_id"] or repo_identity(git_files(Path(cwd))[1] if cwd else None)
                policy["branch"] = policy["branch"] or (git_branch(cwd) if cwd else None)
            session = agent, event["session_id"], event["transcript_path"]
            unmoved = None
            with suppress(sqlite3.Error):  # watching the position must never get in the way of capture
                unmoved = None if paused else spool.unmoved(*session)
            try:
                capture_all(spool, *session, base_url or None, **policy, enabled=not paused, search=search)
            finally:
                with suppress(sqlite3.Error, OSError):
                    stalled = warning = spool.stall_warning(*session, unmoved)
        if paused:
            print("{}")
            return
        if not base_url or not token:
            error = ValueError("ARCHIVUM_URL and ARCHIVUM_TOKEN are required")
            warning = delivery_warning(spool, scope_id, base_url, error, operation == "start")
            raise error
        if operation == "start":
            # Look the repository up while queued captures upload; wait at most a second for it.
            cwd = event.get("cwd") or ""
            found = []
            lookup = threading.Thread(target=lambda: found.append(repo_name(cwd)), daemon=True)
            lookup.start()
            deadline = time.monotonic() + REPO_LOOKUP_SECONDS
        try:
            send_pending(spool, base_url, token, scope_id=scope_id, credential_id=policy["credential_id"],
                         deadline=started + STOP_SENDING_SECONDS if operation == "stop" else None)
        except httpx.HTTPError as error:
            warning = delivery_warning(spool, scope_id, base_url, error, operation == "start") or stalled
            raise
        warning = delivery_warning(spool, scope_id, base_url, None, operation == "start") or stalled
        if operation == "start":
            params = {"q": Path(cwd).name}
            lookup.join(max(0.0, deadline - time.monotonic()))
            if found and found[0]:
                params["repo"] = found[0]
            response = httpx.get(f"{base_url}/v1/brief", headers={"Authorization": f"Bearer {token}"}, params=params, timeout=2)
            response.raise_for_status()
            brief = response.json()["text"]
            print(start_answer(warning, brief) if warning else brief)
        else:
            print(json.dumps({"systemMessage": warning}) if warning else "{}")
    except (ValueError, OSError, httpx.HTTPError, KeyError, sqlite3.Error) as error:
        if operation == "stop":
            warning = unwritable(error) or warning
        print(f"Archivum unavailable: {type(error).__name__}; queued captures remain local.", file=sys.stderr)
        if operation == "stop":
            print(json.dumps({"systemMessage": warning}) if warning else "{}")
        elif warning:
            print(start_answer(warning))
    except Exception as error:
        if operation != "stop":
            raise
        show = True
        with suppress(sqlite3.Error):
            show = spool.should_warn("hook", True, True, False)
        print(f"Archivum unavailable: {type(error).__name__}", file=sys.stderr)
        crash = f"Archivum: saving this conversation failed unexpectedly ({type(error).__name__})." if show else ""
        print(json.dumps({"systemMessage": crash}) if crash else "{}")


def start_answer(warning, brief=""):
    """The warning for the person, and for the agent together with the brief."""
    context = f"{warning}\n\n{brief}" if brief else warning
    return json.dumps({"systemMessage": warning, "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}})


if __name__ == "__main__":
    main()
