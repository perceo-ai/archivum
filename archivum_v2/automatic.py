"""Turns that an automatic Archductor message started, not a person: stored, but not worth a model request."""
import re

# A message as the hooks store it. The time is optional here, so that a message without one is never overlooked.
MESSAGE = re.compile(r"^(?:\[[^\]\n]{10,40}\] )?(user|assistant): ?", re.MULTILINE)
# Whole messages, word for word: with anything before, after or changed, a person may have written it, and the turn is read.
AUTOMATIC = re.compile(
    r"\[Archductor watch\] Your monitored chats changed:\n(?:- [^\n]+\n)+"
    r"Read what happened \(`archductor chat <workspace> --thread <id> --tail \d+`\), act if something needs nudging, and tell me briefly what matters\."
    r"|\[Archductor watch\] Your targets changed\. You now monitor:\n(?:- [^\n]+\n)+"
    r"Take a quick look at their current state and tell me briefly where each stands\."
    # A schedule's own wording differs, so here the opening decides.
    r"|Scheduled update: .+", re.DOTALL)


def is_automatic(text):
    """Whether every user message in a session's text is a known automatic one. In doubt it is not."""
    found = list(MESSAGE.finditer(text))
    if not found or found[0].start() or found[0][1] != "user":
        return False  # not a transcript, or the rest of a turn whose beginning is elsewhere
    ends = [message.start() for message in found[1:]] + [len(text)]
    return all(AUTOMATIC.fullmatch(text[message.end():end].strip()) for message, end in zip(found, ends) if message[1] == "user")
