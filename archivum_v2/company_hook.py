"""Company capture: upload only a turn that was recorded as company when it started.

Nothing here decides what to leave out. A session is recorded when it starts new in the approved
checkout; a turn is recorded, with the server's ticket and the transcript's exact position, when
its prompt is submitted; Stop checks everything again and uploads that span once. Text without a
record is never uploaded, and nothing is queued, so nothing can be sent later. A session's first
turn is never recorded, and only what the person typed and the agent answered counts as text.

Two outcomes other than uploading:
- skip: this turn is lost and the session goes on (first turn, interrupted, late transcript, server away).
- end: the session is forgotten for good, because the agent has now seen text that may not be
  company and could repeat it. Only a new session is recorded again.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import httpx

from .hooks import extract_line, repo_remote
from .redaction import redact_fragment
from .repos import canonical_repo

MAX_TEXT = 1000000  # the server's limit for one source
CLOCK_SLACK = 10.0  # seconds a record may predate the hook that ran for it
REPLY_WAIT = 2.0  # seconds Stop waits for the last reply, which Claude Code may write just after it
NEW_SESSION = ("startup", "clear")
COMMAND_TEXT = ("<command-", "<local-command-", "[Request interrupted by user")
# Blocks that Claude Code and its editor extension add to what the person typed.
ADDED_TAG = re.compile(r"<(/?)(system-reminder|ide_\w+|(?:terminal|browser)(?=[\s>]))", re.IGNORECASE)
CODEX_EDITOR_TEXT = ("# Context from my IDE setup:", "## My request for Codex:")  # headings within the typed text
OWN_ORIGINS = (None, "human", "auto-continuation")  # anything else came from outside the conversation


class End(Exception):
    """This session can no longer be shown to hold only company text."""


class Store:
    """Recorded sessions, kept apart from the private spool."""

    def __init__(self, spool_path):
        self.path = Path(spool_path).with_name("company-turns.sqlite")

    def exists(self):
        return self.path.exists()

    def _run(self, sql, values):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        database = sqlite3.connect(self.path, timeout=5)
        try:
            self.path.chmod(0o600)
            with database:
                database.execute("CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, state TEXT NOT NULL)")
                return database.execute(sql, values).fetchall()
        finally:
            database.close()

    def load(self, key):
        rows = self._run("SELECT state FROM sessions WHERE key = ?", (key,))
        return json.loads(rows[0][0]) if rows else None

    def record(self, key, state):
        self._run("INSERT OR REPLACE INTO sessions VALUES (?, ?)", (key, json.dumps(state)))

    def update(self, key, state):
        """Never recreates a session that another hook ended meanwhile."""
        self._run("UPDATE sessions SET state = ? WHERE key = ?", (json.dumps(state), key))

    def end(self, key):
        try:
            self._run("DELETE FROM sessions WHERE key = ?", (key,))
        except sqlite3.Error:
            self.path.unlink(missing_ok=True)  # losing every record is safe; keeping this one is not


def session_key(agent, event):
    path, session = event.get("transcript_path"), event.get("session_id")
    if not path or not session:
        return None
    return hashlib.sha256(json.dumps([agent, session, str(Path(path).resolve())]).encode()).hexdigest()


def end_session(spool_path, agent, event):
    """Called when the same session runs in private mode."""
    store, key = Store(spool_path), session_key(agent, event)
    if key and store.exists():
        store.end(key)


def record_time(record):
    try:
        return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


def without_added(text):
    """The text without added blocks, or None when it is not certain where one ends."""
    kept, position, inside, seen = [], 0, None, set()
    for tag in ADDED_TAG.finditer(text):
        name = tag[2].lower()
        if inside is None:
            if tag[1] or name in seen:  # the end of a block may have been part of its content
                return None
            kept.append(text[position:tag.start()])
            inside = name
            seen.add(name)
        elif name == inside:
            end = text.find(">", tag.end())
            if not tag[1] or end < 0:
                return None
            inside, position = None, end + 1
    return None if inside else "".join((*kept, text[position:]))


def typed(record):
    """The record without text the agent added in the user's name, or None if it does not say who wrote it.

    Agents record instruction files, notices and command output as user messages. Codex does it with
    the user's personal AGENTS.md, both at the start and after a compaction. Editor extensions add
    the open file or the selection to what the person typed."""
    payload = record.get("payload")
    if isinstance(payload, dict):
        if payload.get("role") != "user":
            return record
        content = payload.get("content")
        kinds = (payload.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds")
        if not isinstance(content, list) or not isinstance(kinds, list) or len(content) != len(kinds):
            return None
        record = {**record, "payload": {**payload, "content": [item for item, kind in zip(content, kinds) if kind == "user.text"]}}
        return None if any(heading in message_text(record) for heading in CODEX_EDITOR_TEXT) else record
    if record.get("type") != "user" or record.get("isCompactSummary"):
        return record
    origin, source = (record.get("origin") or {}).get("kind"), record.get("promptSource")
    if record.get("isMeta") or origin not in (None, "human") or source == "system":
        return {}
    if origin or source:
        content = record["message"].get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        blocks = [{**block, "text": without_added(block["text"])} if isinstance(block, dict) and isinstance(block.get("text"), str) else block
                  for block in blocks]
        if any(isinstance(block, dict) and block.get("text", "") is None for block in blocks):
            return None
        return {**record, "message": {**record["message"], "content": blocks}}
    return {} if message_text(record).startswith(COMMAND_TEXT) else None


def message_text(record):
    return extract_line(json.dumps({**record, "timestamp": None}), redact_content=False).partition(": ")[2]


def search_chunk(record, text):
    """One shared message as session search stores it, or None when redaction cut its beginning."""
    prefix = re.match(r"\[([^\]\n]*)\] (user|assistant): ", text)
    if not prefix or prefix[1] != record["timestamp"]:
        return None
    return {"role": prefix[2], "at": prefix[1], "text": text[prefix.end():]}


def words(text):
    return " ".join((text or "").split())


class Transcript:
    """What was appended after a recorded position, once the text before it is proven unchanged."""

    def __init__(self, path, state, session_id, in_repo):
        self.texts, self.chunks, self.readable, self.oldest, self.reply = [], [], True, None, ""
        self.typed = 0  # messages from the person
        self.key_open = state["key_open"]
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            self.file = [stat.st_dev, stat.st_ino]
            if state["file"] and state["file"] != self.file:
                raise End("the transcript was replaced")
            left = state["position"]
            while left:
                block = stream.read(min(left, 1 << 20))
                if not block:
                    raise End("the transcript shrank")
                digest.update(block)
                left -= len(block)
            if state["prefix"] and digest.hexdigest() != state["prefix"]:
                raise End("the transcript was rewritten")
            self.position, self.complete = state["position"], True
            for line in stream:
                if not line.endswith(b"\n"):
                    self.complete = False  # still being written
                    break
                digest.update(line)
                self.position += len(line)
                self._read(line, state["opened"], session_id, in_repo)
        self.prefix = digest.hexdigest()

    def _read(self, line, opened, session_id, in_repo):
        try:
            record = json.loads(line)
            extract_line(line, redact_content=False)  # rejects anything that is not a transcript record
        except (ValueError, AttributeError):
            self.readable = False
            return
        payload = record.get("payload")
        for cwd in (record.get("cwd"), payload.get("cwd") if isinstance(payload, dict) else None):
            if cwd and not in_repo(cwd):
                raise End("part of it happened outside the company checkout")
        if record.get("sessionId", session_id) != session_id:
            raise End("the transcript holds another session")
        for sent in (record, record.get("attachment")):  # an attachment when it arrived during a turn
            if isinstance(sent, dict) and (sent.get("origin") or {}).get("kind") not in OWN_ORIGINS:
                raise End("it was sent a message that its user did not type")
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command" and not attachment.get("isMeta"):
            self.typed += 1  # typed during a turn, and given to the agent before the turn ended
        own = typed(record)
        text = extract_line(json.dumps(record if own is None else own), redact_content=False)
        if not text:
            return
        when = record_time(record)
        if when is None or when < opened - CLOCK_SLACK:
            raise End("the transcript holds text from before the session")
        self.oldest = min(when, self.oldest or when)
        if record.get("isCompactSummary"):
            return  # restates earlier turns, including skipped ones
        if own is None:
            self.readable = False
        if record.get("type") == "assistant" or (isinstance(payload, dict) and payload.get("role") == "assistant"):
            self.reply = words(message_text(record))
        else:
            self.typed += 1
        if own is None:
            return
        text, self.key_open = redact_fragment(text, self.key_open)
        if text:
            self.texts.append(text)
            self.chunks.append(search_chunk(record, text))


class CompanyHook:
    def __init__(self, agent, event, env, spool_path):
        self.now = time.time()
        self.agent, self.event = agent, event
        self.url, self.token = env.get("ARCHIVUM_URL", "").rstrip("/"), env.get("ARCHIVUM_TOKEN", "")
        self.repo = canonical_repo(env.get("ARCHIVUM_REPO_ID"))
        self.paused = env.get("ARCHIVUM_OFF") == "1"
        self.capturing = env.get("ARCHIVUM_COMPANY_CAPTURE") == "1"
        self.search = env.get("ARCHIVUM_SESSION_SEARCH") == "1"
        self.settings = hashlib.sha256(json.dumps([self.url, self.token, self.repo]).encode()).hexdigest()
        self.store, self.key = Store(spool_path), session_key(agent, event)
        self._repos = {}

    def in_repo(self, cwd):
        if cwd not in self._repos:
            self._repos[cwd] = repo_remote(cwd) == self.repo
        return self._repos[cwd]

    def check_local(self):
        if self.paused:
            raise End("capture was paused")
        if not (self.capturing and self.url and self.token and self.repo):
            raise End("company capture is not set up here")
        if not self.in_repo(self.event.get("cwd") or ""):
            raise End("this is not the company checkout")

    def request(self, path, body, timeout):
        """The response, or None when the server did not answer. A refusal ends the session."""
        try:
            response = httpx.post(self.url + path, json=body, headers={"Authorization": f"Bearer {self.token}"}, timeout=timeout)
        except httpx.HTTPError:
            return None
        if response.status_code in (401, 403):
            raise End("the server refused company capture")
        return response if response.is_success else None

    def read_reply(self, state):
        """`read` for Stop, waiting a moment for the reply the agent says it gave, and whether it is there."""
        expected, deadline = words(self.event.get("last_assistant_message")), time.monotonic() + REPLY_WAIT
        while True:
            latest = dict(state)
            found = self.read(latest)
            complete = not expected or bool(found and found.reply and expected.endswith(found.reply))
            if complete or time.monotonic() > deadline:
                state.update(latest)
                return found, complete
            time.sleep(0.1)

    def read(self, state):
        """New transcript text, moving `state` past it. None when there is no transcript yet."""
        try:
            found = Transcript(self.event["transcript_path"], state, self.event["session_id"], self.in_repo)
        except FileNotFoundError:
            if state["file"]:
                raise End("the transcript is gone") from None
            return None
        state["prompts"] -= found.typed
        if state["prompts"] < 0:
            raise End("part of it ran without company sharing")
        state.update(file=found.file, position=found.position, prefix=found.prefix, key_open=found.key_open)
        return found

    def start(self):
        self.check_local()
        source = self.event.get("source")
        if source == "compact":  # the same process, possibly in the middle of a turn
            return
        if source in NEW_SESSION:
            state = {"settings": self.settings, "opened": self.now, "file": None, "position": 0, "prefix": None, "key_open": False,
                     "opening": True, "prompts": 0, "turn": None}
        else:
            state = self.store.load(self.key)
            if not state:
                return
            if source != "resume" or state["settings"] != self.settings:
                raise End("the session's settings changed")
            state.update(turn=None, prompts=0)
        found = self.read(state)
        if found and found.oldest is not None:
            raise End("it holds text that was not recorded")
        if source in NEW_SESSION:
            response = self.request("/v1/company/sessions", self.identity(), timeout=2)
            if response:
                self.store.record(self.key, {**state, "session": response.json()["session"]})
        else:
            self.store.update(self.key, state)

    def recorded(self):
        """This session's record after repeating the local checks, or None if it has none."""
        state = self.store.load(self.key)
        if state:
            self.check_local()
            if state["settings"] != self.settings:
                raise End("the session's settings changed")
        return state

    def prompt(self):
        state = self.recorded()
        if not state:
            return
        state["turn"] = None  # an interrupted turn is skipped
        found = self.read(state)
        state["prompts"] += 1  # each typed message must have had this hook; a private one did not
        self.store.update(self.key, state)
        if state["opening"]:
            return
        response = self.request("/v1/company/turns", {**self.identity(), "session": state["session"]}, timeout=2)
        if response and found and found.complete:
            state["turn"] = {"ticket": response.json()["turn"], "started": self.now}
            self.store.update(self.key, state)

    def stop(self):
        state = self.recorded()
        if not state:
            return
        turn, state["turn"] = state["turn"], None
        found, complete = self.read_reply(state)
        # Not over until a first turn's reply is written. The same goes for any turn without a ticket.
        state["opening"] = not complete and (state["opening"] or not turn)
        self.store.update(self.key, state)
        if not turn or not complete or not found or not found.readable or not found.texts or found.oldest < turn["started"] - CLOCK_SLACK:
            return
        text = "\n\n".join(found.texts)
        if len(text) <= MAX_TEXT:
            # The server takes search text only when it repeats the turn's text exactly.
            search = {"chunks": found.chunks} if self.search and all(found.chunks) else {}
            self.request("/v1/sources", {**self.identity(), "external_id": "turn", "scope_id": "company", "turn": turn["ticket"], "text": text, **search}, timeout=5)

    def identity(self):
        return {"agent": self.agent, "session_id": self.event["session_id"], "repo_id": self.repo}

    def run(self, operation):
        """Returns why sharing ended for this session, if it just did."""
        if not self.key:
            return None
        try:
            {"start": self.start, "prompt": self.prompt, "stop": self.stop}[operation]()
        except End as reason:
            return self.forget(str(reason))
        except Exception as error:  # any doubt: an unexpected failure must not leave a usable record
            return self.forget(f"unexpected {type(error).__name__}")
        return None

    def forget(self, reason):
        known = self.store.exists() and self.store.load(self.key) is not None
        if known:
            self.store.end(self.key)
        return reason if known else None


def run(operation, agent, event, env, spool_path):
    hook = CompanyHook(agent, event, env, spool_path)
    reason = hook.run(operation)
    if operation == "start":
        if hook.paused:
            print("{}")
        elif not hook.capturing or hook.in_repo(event.get("cwd") or ""):
            cwd = event.get("cwd") or ""
            response = httpx.get(f"{hook.url}/v1/brief", headers={"Authorization": f"Bearer {hook.token}"},
                                 params={"q": Path(cwd).name, "repo": hook.repo or repo_remote(cwd) or ""}, timeout=2)
            response.raise_for_status()
            print(response.json()["text"])
    elif reason:
        print(json.dumps({"systemMessage": f"Archivum: company sharing has ended for this session because {reason}. "
                                           "To share again, start a new session."}))
    elif operation == "stop":
        print("{}")
