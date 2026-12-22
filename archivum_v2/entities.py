"""Entities are derived from topic keys: `owner:*` is the owner, `kind:name:prop` is `kind:name`."""
import re

from .topics import _segment


def entity_key(topic):
    if not topic:
        return None
    parts = topic.split(":")
    if parts[0] == "owner":
        return "owner"
    return ":".join(parts[:2]) if len(parts) >= 3 else None


def entity_matches(topic, entity):
    """Whether a fact's topic belongs to `entity`: a full key (`project:archivum`) or a bare name (`archivum`)."""
    key = entity_key(topic)
    if not key:
        return False
    return key == entity or (":" not in entity and key.split(":")[-1] == entity)


def normalize_name(value):
    """A name or repo as entity names are written: `perceo-ai/Archivum.git` → `archivum`."""
    value = (value or "").strip().lower().removesuffix(".git")
    return _segment(re.split(r"[/:]", value.rstrip("/"))[-1]) if ":" not in value or "/" in value else _segment(value)


def words(text):
    return " ".join(re.findall(r"\w+", (text or "").lower()))


def named_in(query, name):
    """Whether the query names `name` (`perceo-control` matches "perceo control")."""
    name = words(name)
    return bool(name) and f" {name} " in f" {words(query)} "
