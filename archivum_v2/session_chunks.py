"""Transcript chunks: the limits shared with the server, and their collection in the capture hooks.

Kept free of heavy imports because the hooks load it.
"""
import json
import re
import subprocess
from datetime import datetime, timezone

from .error_redaction import key_left_open, redact_error

ERROR_BYTES = 2048
MAX_ERRORS = 100  # per capture
CUT = " …[cut]"


def cap_error(text, limit=ERROR_BYTES):
    """At most `limit` bytes of an already redacted tool error."""
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    return encoded[:limit - len(CUT.encode())].decode(errors="ignore") + CUT


def repo_identity(remote):
    """`host/owner/repo` for a git remote, without any credentials in its URL; None when there is none."""
    value = re.sub(r"^[a-z][a-z0-9+.-]*://", "", (remote or "").strip().lower())
    value = value.rsplit("@", 1)[-1].rstrip("/").removesuffix(".git")
    if ":" in value and "/" in value:
        value = value.replace(":", "/", 1)
    return value or None


def git_branch(cwd):
    """The checked-out branch, or None."""
    try:
        result = subprocess.run(["git", "-C", cwd, "branch", "--show-current"], capture_output=True, text=True, errors="replace", timeout=0.5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def tool_errors(record):
    """Texts of the failed tool calls in a Claude or Codex transcript record.

    Anything not clearly marked as a failure is left out, so successful output is never kept.
    """
    if record.get("type") == "user" and isinstance(record.get("message"), dict):
        content = record["message"].get("content")
        failed = [item for item in content if isinstance(item, dict) and item.get("type") == "tool_result" and item.get("is_error") is True] \
            if isinstance(content, list) else []
        return [text for text in (_plain(item.get("content")) for item in failed) if text]
    payload = record.get("payload")
    if record.get("type") == "response_item" and isinstance(payload, dict) and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
        output = payload.get("output")
        if isinstance(output, list):
            return _codex_script_failures(output)
        text = _codex_failure(output)
        return [text] if text else []
    return []


def _plain(content):
    if isinstance(content, list):
        content = "\n".join(item["text"] for item in content if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str))
    return content.strip() if isinstance(content, str) else ""


def _parsed(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _codex_script_failures(items):
    """Failures in the list form: a status header, then each text the tool script printed.

    A command result is recognised wherever the script put it, by its exit code next to its timing."""
    texts = [item["text"] for item in items if isinstance(item, dict) and isinstance(item.get("text"), str)]
    if not texts:
        return []
    failures, waiting = [], [_parsed(text) for text in reversed(texts[1:])]
    while waiting:
        value = waiting.pop()
        if isinstance(value, list):
            waiting.extend(reversed(value))
        elif isinstance(value, dict):
            code = value.get("exit_code")
            if "wall_time_seconds" in value and isinstance(code, int):
                failures.append(_plain(value.get("output")) if code != 0 else "")
            else:
                waiting.extend(reversed(list(value.values())))
    if texts[0].startswith("Script failed\n"):
        failures += [text.partition("\n")[2].strip() for text in texts[1:] if text.startswith("Script error:\n")]
    return [text for text in failures if text]


def _codex_failure(output):
    if not isinstance(output, str):
        return ""
    parsed = _parsed(output)
    if isinstance(parsed, dict) and isinstance(parsed.get("metadata"), dict):
        code = parsed["metadata"].get("exit_code")
        return _plain(parsed.get("output")) if isinstance(code, int) and code != 0 else ""
    # The exit code counts only in the header Codex writes before the output itself.
    header, separator, body = output.partition("\nOutput:\n")
    code = re.search(r"^(?:Exit code:|Process exited with code) (-?\d+)$", header, re.MULTILINE)
    return body.strip() if separator and code and int(code[1]) != 0 else ""


class Collector:
    """Gathers one capture's chunks. Each record's own time decides, not its place in the file, so
    history copied into a resumed or forked transcript is left out."""

    def __init__(self, database, agent, session_id, scope_id):
        row = database.execute("SELECT since FROM search_sessions WHERE agent = ? AND session_id = ? AND scope_id = ?",
                               (agent, session_id, scope_id)).fetchone()
        self.since = datetime.fromisoformat(row[0]) if row and row[0] else None
        self.chunks, self.errors, self.error_key_open = [], 0, False

    def add(self, line, text, key_open=False):
        """`text` is the record's message as already redacted for ordinary capture, or empty.
        `key_open` says a private key begun in an earlier message has not ended yet."""
        if not self.since:
            return
        record = json.loads(line)
        when = record.get("timestamp")
        try:
            parsed = datetime.fromisoformat(when)
            if (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)) < self.since:
                return
        except (TypeError, ValueError):
            return
        if text:
            source = record.get("message") if record["type"] in ("user", "assistant") else record["payload"]
            self.chunks.append({"role": source["role"], "at": when, "text": re.sub(r"^(?:\[[^\]\n]*\] )?(?:user|assistant): ", "", text)})
        for error in tool_errors(record):
            inside_key = self.error_key_open or key_open
            self.error_key_open = key_left_open(error, inside_key)
            safe = "" if inside_key else redact_error(error)
            if safe.strip() and self.errors < MAX_ERRORS:
                self.errors += 1
                self.chunks.append({"role": "error", "at": when, "text": cap_error(safe)})

    def store(self, database, external_id):
        if self.chunks:
            database.execute("INSERT OR IGNORE INTO queue_chunks(external_id, chunks) VALUES (?, ?)", (external_id, json.dumps(self.chunks)))
