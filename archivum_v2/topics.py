import re

# Kinds a topic key may start with, and common aliases models produce.
KINDS = {"owner", "person", "project", "machine", "service", "org", "tool"}
ALIASES = {
    "user": "owner", "me": "owner", "self": "owner",
    "people": "person", "contact": "person",
    "repo": "project", "app": "project",
    "host": "machine", "server": "machine", "vm": "machine", "device": "machine",
    "company": "org", "organization": "org", "organisation": "org", "team": "org",
}
VAGUE = {
    "general", "misc", "miscellaneous", "other", "unknown", "none", "null", "n-a", "na", "info",
    "information", "notes", "note", "stuff", "topic", "fact", "facts", "details", "infrastructure",
    "infra", "preferences", "preference", "hardware", "software", "settings", "config",
}
MAX_LENGTH = 120


def _segment(value):
    # A slash would make the entity key unusable in a URL path, so it becomes a hyphen too.
    value = re.sub(r"[\s_/]+", "-", value.strip().lower())
    value = re.sub(r"[^a-z0-9.\-]", "", value)
    return re.sub(r"-{2,}", "-", value).strip("-.")


def normalize_topic(topic):
    """Return a specific kind:name:property key, or None when the topic is vague or malformed.

    Facts are never rejected for their topic; a topic that does not fit is stored as null.
    """
    if not isinstance(topic, str):
        return None
    segments = [_segment(part) for part in topic.split(":")]
    segments = [part for part in segments if part]
    if not segments:
        return None
    kind = ALIASES.get(segments[0], segments[0])
    segments[0] = kind
    if kind not in KINDS:
        return None
    minimum = 2 if kind == "owner" else 3
    if len(segments) < minimum or any(part in VAGUE for part in segments[1:2]):
        return None
    if kind != "owner" and segments[-1] in VAGUE:
        return None
    key = ":".join(segments)
    return key if len(key) <= MAX_LENGTH else None
