"""Who said what in a session's text. Rules and wishes that no message of the owner can have stated are credited to who did.

Only what is certain is changed: with any message in the text so far that may be the owner's, facts stay as the model wrote them."""
import re

from .automatic import AROUND, AUTOMATIC, PERSON, SCHEDULED, only_blocks, without_blocks
from .replacing import STAMP

OWNER, AUTOMATED, UNKNOWN = "owner", "an automatic message", "an unknown sender"
SUMMARY, UNNAMED = "a summary of the session", "another agent"
SCHEDULE = "the schedule "
SYSTEM = re.compile(r"<(system-reminder|archductor_hidden_instruction)(?: [^>\n]*)?>|</(system-reminder|archductor_hidden_instruction)>")
SENDER = re.compile(r'<cross-session-message[^>\n]*? from-name="([^"\n]{1,60})"')
# "From Willow (agent manager)." is a sender. A sentence that goes on is not: "From Willow I want fewer reports".
ENDS = r"(?=[^\S\n]*(?:[.,:;–—-]|\n|$))"
MANAGER = re.compile(r"From ([^\n.,:;()]{1,40}?) \((?:the )?(?:agent )?manager\)" + ENDS)
# The line Archductor, or our own hook, puts above what the owner did not type; below a slash command, which has to come first.
MARK = re.compile(r"\[(?:Archductor|Archivum)\] Sent (?:by (manager|agent): ([^\n()\[\]<>]{1,60})(?: \(chat #\d+\))?|by: (unknown)|(automatically)|by schedule: ([^\n()\[\]<>]{1,60}))")
# Such a line of a later version. Above a message it needs words below it: alone it may be the owner's question about it.
LATER = re.compile(r"\[Archductor\] Sent [^\n]*\n")
# Codex could not go on with a chat, so Archductor puts a summary of its older messages above the new one.
RECOVERED = re.compile(r"Archductor recovered this chat because the previous Codex native thread could not be resumed\..*?\nCurrent user message:[^\S\n]*\n", re.DOTALL)
NAME = re.compile(r"[^\w .'-]")

# What the owner wants, as the model words it. It sometimes adds a name: "The owner Willow approved".
SUBJECT = r"The owner(?:,? \(?(?P<name>[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2})\)?,?)?"
WILL = re.compile(
    SUBJECT + r"(?: (?:also|never|still|now|always|\w+ly))? (?:has|gave|set|made|wants?|prefers?|requires?|decided|chose|prohibits?|prohibited|"
    r"forbids?|forbade|instructed|told|asked|requested|approved|confirmed|agreed|accepted|granted|permits?|permitted|rejected|declined|allows?|allowed|"
    r"authorized|insists?|insisted|expects?|(?:does not|doesn't) (?:want|allow|need|like)|likes|dislikes|needs|would like|wished|wishes|"
    r"approves|confirms|agrees|must (?:be asked|approve|confirm|agree)|has to (?:be asked|approve|confirm|agree))\b")
# Of these verbs, some also tell plain facts: "The owner has a cat".
DONE = (r"(?: \w+ly| also| already| now)? (?:decided|chosen|prohibited|forbidden|instructed|told|asked|requested|approved|confirmed|agreed|accepted|granted|"
        r"permitted|rejected|declined|allowed|authorized|insisted|to (?:be asked|approve|confirm|agree))\b")
PLAIN = re.compile(SUBJECT + rf"(?: \w+)? (?:has(?!{DONE})|gave|set|made)\b" + r"(?!.{0,40}\b(?:rules?|preference|approval|permission|policy|limit|instructions?)\b)")
WHOSE = re.compile(r"The owner's (?=(?:\w+ ){0,3}?(?:rules?|preferences?|wish(?:es)?|decisions?|instructions?|policy|approval|permission|consent) )")

# The answer to a question dialog is not in the text. The agent's reply shows that there was one: "You chose DuckDB".
CHOICE = re.compile(r"\byou(?:'ve| have)? (?:chose|chosen|picked|selected|answered|decided)\b|\byour (?:answer|choice|pick|decision)\b|"
                    r"\b(?:owner|user)(?:'s)? (?:chose|chosen|picked|selected|answered|answer|choice)\b", re.IGNORECASE)


def is_will(text):
    """Whether a fact states a rule, wish, approval or decision of the owner."""
    return bool(WHOSE.match(text) or WILL.match(text) and not PLAIN.match(text))


def speaker(message, managers=()):
    """Who wrote one user message: the owner, a name, or an automatic message. In doubt it is the owner."""
    message = message.strip()
    if AUTOMATIC.fullmatch(message):
        return AUTOMATED
    typed = without_blocks(SYSTEM, message)[0].strip()
    recovered = RECOVERED.match(typed)
    if recovered and len(re.findall(r"^Current user message:", typed, re.MULTILINE)) > 1:
        return OWNER  # which of them begins the new message is not certain
    if recovered:
        return speaker(typed[recovered.end():], managers)
    if not typed:
        return AUTOMATED if message else OWNER
    below = typed if typed.startswith("/") else ""
    if typed.startswith(("<command-message>", "<command-name>")) and typed.endswith("</command-args>"):  # how Claude Code keeps a slash command
        below = typed.removesuffix("</command-args>").rpartition("<command-args>")[2].strip()
    mark = MARK.fullmatch(typed.split("\n", 1)[0].rstrip()) or MARK.fullmatch(below.rsplit("\n", 1)[-1])
    if typed.split("\n", 1)[0].rstrip() == "[Archivum] Summary of the session":
        return SUMMARY
    later = LATER.match(typed) or LATER.match(below.rpartition("\n\n")[2] + "\n")
    if mark and mark[5]:
        # Words below what Archductor adds are the owner's, who pasted the message.
        added = list(SCHEDULED.finditer(typed))
        pasted = added and typed[added[-1].end():].removesuffix("</command-args>").strip() not in ("", mark[0])
        return OWNER if not later or pasted else "a schedule" if mark[5] == "unnamed" else f"{SCHEDULE}{named(mark[5])}"
    if mark:
        kind, name, unknown = mark.groups()[:3]
        return UNKNOWN if unknown else AUTOMATED if not kind else ("a manager" if kind == "manager" else UNNAMED) if name == "unknown" else named(name)
    if later:
        return UNKNOWN
    if only_blocks(typed):
        name = SENDER.search(typed)
        return named(name[1]) if name else UNNAMED if "<cross-session-message" in typed else AUTOMATED
    sender = MANAGER.match(typed)
    if sender:
        return named(sender[1])
    for manager in managers:
        if re.match(rf"From {re.escape(manager)}(?: \([^()\n]*\))?{ENDS}", typed):
            return manager
    return OWNER


def named(name):
    return " ".join(NAME.sub(" ", name).split()) or UNNAMED


def speakers(text, end=None, managers=()):
    """Who wrote the user messages of text[:end], in order. Empty when a part of it has no certain speaker.

    The whole text is read, because a piece of it can begin inside a message."""
    end = len(text) if end is None else end
    found = list(STAMP.finditer(text))
    if not found or found[0].start() or len(PERSON.findall(text)) != sum(message[0].endswith("user: ") for message in found):
        return []  # a note, the rest of a turn whose beginning is elsewhere, or a message without its time
    borders = [message.start() for message in found[1:]] + [len(text)]
    said = [(message, text[message.end():border]) for message, border in zip(found, borders) if message.start() < end]
    who = [speaker(words, managers) for message, words in said if message[0].endswith("user: ")]
    return who if said[0][0][0].endswith("user: ") else []


def replies(text, end=None):
    """The agent's messages in text[:end]."""
    found = list(STAMP.finditer(text, 0, len(text) if end is None else end))
    borders = [message.start() for message in found[1:]] + [end]
    return [text[message.end():border] for message, border in zip(found, borders) if message[0].endswith("assistant: ")]


def credited(facts, text, end=None, managers=(), known=lambda text: False):
    """The facts of a piece of text that ends at `end`, with the rules and wishes the owner cannot have stated there credited to who did.

    `known` says whether the owner may have stated a fact in the same words before: repeating it does not make it someone else's."""
    who = speakers(text, end, managers)
    if not who or OWNER in who or not isinstance(facts, list):
        return facts
    name = next((one for one in reversed(who) if one not in (AUTOMATED, SUMMARY)), SUMMARY if SUMMARY in who else AUTOMATED)
    # Only when the text speaks of the owner can it have passed on what the owner wants.
    passed_on = re.search(r"\b(?:owner|your user)\b", AROUND.sub("", text[:end]), re.IGNORECASE)
    scheduled = [one for one in who if one == "a schedule" or one.startswith(SCHEDULE)]
    older = SUMMARY in who or RECOVERED.search(text[:end])  # repeats what was said before, also by the owner
    if name not in (AUTOMATED, SUMMARY) and (older or any(CHOICE.search(words) for words in replies(text, end))):
        name, passed_on = f"a conversation with {name}", True  # it may be the owner's own decision
    elif scheduled:  # the owner or an agent wrote its prompt, once, perhaps long ago
        name, passed_on = name if name in scheduled else f"a conversation with {name}", True
    return [credit(fact, name, passed_on) if isinstance(fact, dict) and isinstance(fact.get("text"), str) and not known(fact["text"].strip()) else fact
            for fact in facts]


def credit(fact, name, passed_on):
    text, topic = fact["text"].strip(), fact.get("topic")
    if is_will(text):
        subject = re.match(SUBJECT, text)
        if name in (AUTOMATED, SUMMARY):  # these want nothing themselves: a summary repeats it, or the agent wrote it in its answer
            text = f"According to {'an agent' if name == AUTOMATED else name}, t{text[1:]}"
        elif subject["name"] == name or not subject["name"] and not passed_on:  # the model took the sender for the owner
            text = name[0].upper() + name[1:] + text[subject.end():]
        else:
            text = f"According to {name}, t{text[1:]}"
    if isinstance(topic, str) and topic.startswith("owner:"):
        topic = None  # the owner's profile is made of what the owner said
    return {**fact, "text": text, "topic": topic}


def is_instruction(text, who):
    """Whether a stored fact is a rule or wish credited to one of these speakers."""
    return text.startswith("According to ") or any(
        text.lower().startswith(name.lower() + " ") and is_will("The owner" + text[len(name):]) for name in who)


def under_one_name(stored, other, texts, managers=()):
    """The words of the fact `stored` for a comparison with the fact `other`: credited to its sender, when `other` is.

    Facts from before rules were credited say "The owner" also when a manager gave them, and would look like another person's.
    `texts` are all texts that stated `stored`. In any doubt about who gave it, its own words stay."""
    senders, worded = set(), set()
    for text in texts:
        who = set(speakers(text, managers=managers)) - {AUTOMATED}
        if not who:
            return stored
        senders |= who
        worded.add(credited([{"text": stored}], text, managers=managers)[0]["text"])
    if len(senders) != 1 or len(worded) != 1 or senders & {OWNER, SUMMARY, UNKNOWN, UNNAMED, "a manager"}:
        return stored
    [name], [words] = senders, worded

    def form(text):
        if text.startswith(f"According to {name}, the owner"):
            return "passed on"
        rule = "The owner" + text[len(name):]
        return "own" if text.lower().startswith(name.lower() + " ") and is_will(rule) and not re.match(SUBJECT, rule)["name"] else None
    return words if form(words) and form(words) == form(other) else stored


def may_replace_by_speaker(old, old_sources, new, new_sources):
    """Whether the fact `new` may replace `old`, by who spoke in the texts that stated each: lists as from speakers().

    What an agent reports can make a fact outdated, but not a rule or wish of the owner. What an agent
    or a manager wants replaces nothing that the owner may have said."""
    def owners(text, sources):  # what is credited to someone is not the owner's, whoever else speaks in that text
        return not credited_to_someone(text, sources) and any(not who or OWNER in who for who in sources)

    def credited_to_someone(text, sources):
        return is_instruction(text, [name for who in sources for name in who if name != OWNER])
    if owners(new, new_sources) or not owners(old, old_sources):
        return True
    return not (is_will(old) or credited_to_someone(new, new_sources))
