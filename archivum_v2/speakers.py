"""Who said what in a session's text. Rules and wishes that no message of the owner can have stated are credited to who did.

Only what is certain is changed: with any message in the text so far that may be the owner's, facts stay as the model wrote them."""
import re

from .automatic import AROUND, AUTOMATIC, BLOCKS
from .replacing import STAMP

OWNER, AUTOMATED, UNKNOWN = "owner", "an automatic message", "an unknown sender"
UNNAMED = "another agent"
SYSTEM = re.compile(r"<system-reminder(?: [^>\n]*)?>.*?</system-reminder>", re.DOTALL)
SENDER = re.compile(r'<cross-session-message[^>\n]*? from-name="([^"\n]{1,60})"')
# "From Willow (agent manager)." A sentence such as "From now on Willow may merge" is not a sender.
MANAGER = re.compile(r"From ([^\n.,:;()]{1,40}?) \((?:the )?(?:agent )?manager\)(?=[\s.,:]|$)")
# The line Archductor puts above what the owner did not type; below a slash command, which has to come first.
MARK = re.compile(r"\[Archductor\] Sent (?:by (manager|agent): ([^\n()\[\]<>]{1,60})(?: \(chat #\d+\))?|by: (unknown)|(automatically))")
NAME = re.compile(r"[^\w .'-]")

# What the owner wants, as the model words it. It sometimes adds a name: "The owner Willow approved".
SUBJECT = r"The owner(?:,? \(?(?P<name>[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2})\)?,?)?"
WILL = re.compile(
    SUBJECT + r"(?: (?:also|never|still|now|always|\w+ly))? (?:has|gave|set|made|wants?|prefers?|requires?|decided|chose|prohibits?|prohibited|"
    r"forbids?|forbade|instructed|told|asked|requested|approved|confirmed|agreed|accepted|granted|permits?|permitted|rejected|declined|allows?|allowed|"
    r"authorized|insists?|insisted|expects?|does not (?:want|allow|need|like)|likes|dislikes)\b")
# Of these verbs, some also tell plain facts: "The owner has a cat".
PLAIN = re.compile(SUBJECT + r"(?: \w+)? (?:has|gave|set|made)\b(?!.{0,40}\b(?:rules?|preference|approval|permission|policy|limit|instructions?)\b)")
WHOSE = re.compile(r"The owner's (?=(?:\w+ ){0,3}?(?:rules?|preferences?|wish(?:es)?|decisions?|instructions?|policy) )")


def is_will(text):
    """Whether a fact states a rule, wish, approval or decision of the owner."""
    return bool(WHOSE.match(text) or WILL.match(text) and not PLAIN.match(text))


def speaker(message, managers=()):
    """Who wrote one user message: the owner, a name, or an automatic message. In doubt it is the owner."""
    message = message.strip()
    if AUTOMATIC.fullmatch(message):
        return AUTOMATED
    typed = SYSTEM.sub("", message).strip()
    if not typed:
        return AUTOMATED if message else OWNER
    mark = MARK.fullmatch(typed.split("\n", 1)[0].rstrip()) or typed.startswith("/") and MARK.fullmatch(typed.rsplit("\n", 1)[-1])
    if mark:
        kind, name, unknown, _ = mark.groups()
        return UNKNOWN if unknown else AUTOMATED if not kind else ("a manager" if kind == "manager" else UNNAMED) if name == "unknown" else named(name)
    if BLOCKS.search(typed) and not AROUND.sub("", BLOCKS.sub("", typed)).strip():
        name = SENDER.search(typed)
        return named(name[1]) if name else UNNAMED if "<cross-session-message" in typed else AUTOMATED
    sender = MANAGER.match(typed)
    if sender:
        return named(sender[1])
    for manager in managers:
        if re.match(rf"From {re.escape(manager)}(?=[\s.,:;(]|$)", typed):
            return manager
    return OWNER


def named(name):
    return " ".join(NAME.sub(" ", name).split()) or UNNAMED


def speakers(text, end=None, managers=()):
    """Who wrote the user messages of text[:end], in order. Empty when a part of it has no certain speaker.

    The whole text is read, because a piece of it can begin inside a message."""
    end = len(text) if end is None else end
    found = list(STAMP.finditer(text))
    if not found or found[0].start():
        return []  # a note, or the rest of a turn whose beginning is elsewhere
    borders = [message.start() for message in found[1:]] + [len(text)]
    said = [(message, text[message.end():border]) for message, border in zip(found, borders) if message.start() < end]
    who = [speaker(words, managers) for message, words in said if message[0].endswith("user: ")]
    return who if said[0][0][0].endswith("user: ") else []


def credited(facts, text, end=None, managers=()):
    """The facts of a piece of text that ends at `end`, with the rules and wishes the owner cannot have stated there credited to who did."""
    who = speakers(text, end, managers)
    if not who or OWNER in who or not isinstance(facts, list):
        return facts
    name = next((one for one in reversed(who) if one != AUTOMATED), AUTOMATED)
    # Only when the text speaks of the owner can it have passed on what the owner wants.
    passed_on = re.search(r"\b(?:owner|your user)\b", AROUND.sub("", text[:end]), re.IGNORECASE)
    return [credit(fact, name, passed_on) if isinstance(fact, dict) and isinstance(fact.get("text"), str) else fact for fact in facts]


def credit(fact, name, passed_on):
    text, topic = fact["text"].strip(), fact.get("topic")
    if is_will(text):
        subject = re.match(SUBJECT, text)
        if subject["name"] == name or not passed_on:  # the model took the sender for the owner
            text = name[0].upper() + name[1:] + text[subject.end():]
        else:
            text = f"According to {name}, t{text[1:]}"
    if isinstance(topic, str) and topic.startswith("owner:"):
        topic = None  # the owner's profile is made of what the owner said
    return {**fact, "text": text, "topic": topic}
