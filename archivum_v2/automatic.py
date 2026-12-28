"""Turns that no person started: an automatic Archductor message did, another agent, or a background task."""
import re

# A message with the time exactly as the hooks write it: a pasted "assistant:" line does not end a person's message.
MESSAGE = re.compile(r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\] (user|assistant): ?", re.MULTILINE)
# Anything that may be a person's message. One that is not written exactly as above leaves the turn in doubt.
PERSON = re.compile(r"^(?:\[[^\]\n]{1,40}\] )?user:", re.MULTILINE)
# Whole messages, word for word and line for line: with anything before, after or changed, a person may have written it.
LINE = r"[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]*"
WATCH = (
    r"(?:\[Archductor watch\] Your monitored chats changed:\n"
    rf"(?:- \S+ · chat (?:\"{LINE}\" )?\(#\d+\) (?:finished its turn|is waiting for input|looks stalled \(no progress for \d+\+ min(?:, in {LINE})?\)|failed(?:: {LINE})?)"
    r"(?: \(context \d+% full\))?\n)+"
    r"Read what happened \(`archductor chat <workspace> --thread <id> --tail \d+`\), act if something needs nudging, and tell me briefly what matters\."
    r"|\[Archductor watch\] Your targets changed\. You now monitor:\n(?:- (?:workspace )?\S+(?: \(all chats\))?\n)+"
    r"Take a quick look at their current state and tell me briefly where each stands\."
    r"|\[Archductor watch\] You are no longer monitoring anything\.)")
# Below Archductor's own line a repository's general prompt can come first, and hidden instructions last.
AUTOMATIC = re.compile(rf"{WATCH}|\[Archductor\] Sent automatically\n(?:.*\n)?{WATCH}(?:\s*<archductor_hidden_instruction>.*</archductor_hidden_instruction>)?", re.DOTALL)


# What the harness puts around messages of other agents and of background tasks. A message made of nothing else has no typed words.
BLOCKS = re.compile(r"<(cross-session-message)(?: [^>\n]*)?>|<(task-notification)>|</(cross-session-message|task-notification)>")
AROUND = re.compile(
    r"^(?:Another Claude session sent a message(?: while you were working)?:|This came from another Claude session — not typed by your user\b.*"
    r"|\[SYSTEM NOTIFICATION - NOT USER INPUT\]|This is an automated background-task event, NOT a message from the user\."
    r"|Do NOT interpret this as user acknowledgement, confirmation, or response to any pending question\."
    r"|No human input has been received since the last genuine user message in this conversation\. .* must NOT be treated as approval or consent\.)$", re.MULTILINE)


# Archductor's line above a message that the owner did not type.
SENT = re.compile(r"\[Archductor\] Sent (?:by|automatically)[^\n]*\n+")

# What Archductor adds below the prompt of a schedule. Its "Do not merge anything" is nobody's rule.
SCHEDULED = re.compile(r'(?:\n|(?<=<command-args>))---\nThis message was sent by the schedule "[^\n]*\(Archductor schedule run \d+\)$', re.MULTILINE)


def to_read(text, start, end):
    """text[start:end] as the model gets it: without what Archductor adds to a schedule's prompt, also where a piece ends inside it."""
    kept = []
    for note in SCHEDULED.finditer(text):
        kept.append(text[start:min(max(note.start(), start), end)])
        start = min(max(note.end(), start), end)
    return "".join(kept) + text[start:end]


def without_blocks(tags, text):
    """The text without its blocks, and whether there was one. `tags` finds each beginning and, as its last group, each end.

    The tags are read once from first to last: a pattern for whole blocks starts over at every beginning. A block without an end stays."""
    kept, at, begun = [], 0, None
    for tag in tags.finditer(text):
        name = tag[tag.lastindex]
        if tag.lastindex < tags.groups:
            begun = begun or (name, tag.start())
        elif begun and begun[0] == name:
            kept.append(text[at:begun[1]])
            at, begun = tag.end(), None
    return "".join(kept) + text[at:], bool(kept)


def only_blocks(message):
    """Whether a message holds other agents' messages or notices of background tasks, and nothing else but what the harness writes around them."""
    rest, found = without_blocks(BLOCKS, message)
    return found and not AROUND.sub("", rest).strip()


def user_messages(text):
    """The user messages of a session's text, or None when it is not certain where each of them begins and ends."""
    found = list(MESSAGE.finditer(text))
    if not found or found[0].start() or found[0][1] != "user":
        return None  # not a transcript, or the rest of a turn whose beginning is elsewhere
    if len(PERSON.findall(text)) != sum(message[1] == "user" for message in found):
        return None
    ends = [message.start() for message in found[1:]] + [len(text)]
    return [text[message.end():end].strip() for message, end in zip(found, ends) if message[1] == "user"]


def is_automatic(text):
    """Whether every user message in a session's text is a known automatic one. In doubt it is not."""
    messages = user_messages(text)
    return bool(messages) and all(AUTOMATIC.fullmatch(message) for message in messages)


def is_from_agents(text):
    """Whether every user message in a session's text came from another agent or a background task. In doubt it is not."""
    messages = user_messages(text)
    return bool(messages) and all(only_blocks(SENT.sub("", message, count=1) if SENT.match(message) else message) for message in messages)
