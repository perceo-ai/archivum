"""Turns that an automatic Archductor message started, not a person. They are read after everything else."""
import re

# A message with the time exactly as the hooks write it: a pasted "assistant:" line does not end a person's message.
MESSAGE = re.compile(r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\] (user|assistant): ?", re.MULTILINE)
# Anything that may be a person's message. One that is not written exactly as above leaves the turn in doubt.
PERSON = re.compile(r"^(?:\[[^\]\n]{1,40}\] )?user:", re.MULTILINE)
# Whole messages, word for word and line for line: with anything before, after or changed, a person may have written it.
AUTOMATIC = re.compile(
    r"\[Archductor watch\] Your monitored chats changed:\n"
    r"(?:- \S+ · chat \"[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]*\" \(#\d+\) (?:finished its turn|is waiting for input)\n)+"
    r"Read what happened \(`archductor chat <workspace> --thread <id> --tail \d+`\), act if something needs nudging, and tell me briefly what matters\."
    r"|\[Archductor watch\] Your targets changed\. You now monitor:\n(?:- workspace \S+ \(all chats\)\n)+"
    r"Take a quick look at their current state and tell me briefly where each stands\.")


def is_automatic(text):
    """Whether every user message in a session's text is a known automatic one. In doubt it is not."""
    found = list(MESSAGE.finditer(text))
    if not found or found[0].start() or found[0][1] != "user":
        return False  # not a transcript, or the rest of a turn whose beginning is elsewhere
    if len(PERSON.findall(text)) != sum(message[1] == "user" for message in found):
        return False
    ends = [message.start() for message in found[1:]] + [len(text)]
    return all(AUTOMATIC.fullmatch(text[message.end():end].strip()) for message, end in zip(found, ends) if message[1] == "user")
