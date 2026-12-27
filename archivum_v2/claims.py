"""Whose claim a company fact is, read from its author and topic and never from its wording.

A topic about a thing (project, machine, service, org, tool) is shared: every member may replace
or correct it. Every other claim is personal. `person:<member>:...` is about that member, and a
claim about nobody we know, or with no topic, is its author's.
"""
from .topics import _segment, normalize_topic

PERSONAL = ("owner", "person")


def member_key(user_id):
    """How a user's id is written inside a topic: `carol_x` is `person:carol-x:...`."""
    return _segment(user_id)


def member_named(name, members):
    """The one member a topic's name can mean, or None."""
    found = [member for member in members if member_key(member) == _segment(name)]
    return found[0] if len(found) == 1 else None


def claim_topic(topic, subject, author, members):
    """The topic to store. `subject` is the extractor's: a member, "author", or None when it named none."""
    topic = normalize_topic(topic)
    if not topic:
        return None
    kind, *rest = topic.split(":")
    if subject is not None or kind == "owner":
        person = member_named(subject, members) if isinstance(subject, str) else None
        if not person and kind == "person" and subject != "author":
            return topic  # about someone outside the team
        rest = rest[1:] if kind == "person" else rest
        about = "-".join(rest) if kind not in PERSONAL else ":".join(rest)
        return f"person:{member_key(person or author)}:{about}"
    return topic


def claim_subject(topic, author, members):
    """The user a stored claim is about, or None when it is shared."""
    kind, *rest = (topic or "owner").split(":")
    if kind not in PERSONAL:
        return None
    return (member_named(rest[0], members) if kind == "person" and rest else None) or author


def may_replace(user_id, fact, members):
    subject = claim_subject(fact["topic"], fact["author_id"], members)
    return subject is None or user_id in (subject, fact["author_id"])
