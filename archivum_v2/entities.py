"""Entities are derived from topic keys: `owner:*` is the owner, `kind:name:prop` is `kind:name`."""
import re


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


def words(text):
    return " ".join(re.findall(r"\w+", (text or "").lower()))


def named_in(query, key):
    """Whether the query names this entity (`perceo-control` matches "perceo control"). The owner is never named."""
    if key == "owner":
        return False
    name = words(key.split(":", 1)[1])
    return bool(name) and f" {name} " in f" {words(query)} "
