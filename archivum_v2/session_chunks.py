"""Limits and helpers for transcript chunks, shared by the capture hooks and the server.

Kept free of heavy imports because the hooks load it.
"""
import re

ERROR_BYTES = 2048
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
