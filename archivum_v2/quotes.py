"""Conversations in which the owner and others speak: the model sees who wrote each message, and a rule, wish or
decision counts as the owner's only with words of theirs that the code finds in one of their messages."""
import re

from .automatic import AROUND, BLOCKS
from .replacing import STAMP
from .speakers import AUTOMATED, OWNER, SENDER, SUMMARY, SYSTEM, credit, is_will, named as sender_name, speaker, speakers

RECOVERED_START = "Archductor recovered this chat because the previous Codex native thread could not be resumed."
NEW_MESSAGE = re.compile(r"^Current user message:[^\S\n]*$", re.MULTILINE)

PROMPT = (
    "\nSeveral people or programs write in this source. Each message begins with who wrote it. Only a message that begins with \"owner:\" "
    "holds the owner's words, up to \"not written by the owner:\" and not what is quoted or pasted into it from others. A rule, wish, decision or approval belongs to who stated it: "
    "name them in f, never the owner for someone else's. For each rule, wish, decision or approval of the owner add q: the few words "
    "of the owner that state it, copied exactly from a message that begins with \"owner:\". When the owner only agrees to a question or suggestion, "
    "q is their answer, such as \"yes\"."
)
FEW = 3  # a shorter quote must open the owner's message, as a "yes" does


def messages(text, managers=()):
    """(start, start of the words, end, writer) of each message; the writer is None for the agent."""
    found = list(STAMP.finditer(text))
    borders = [message.start() for message in found[1:]] + [len(text)]
    return [(message.start(), message.end(), border, speaker(text[message.end():border], managers) if message[0].endswith("user: ") else None)
            for message, border in zip(found, borders)]


def not_typed(message):
    """(start, end) of the parts of an owner's message that others wrote: system text, messages of other agents, notices,
    and the older messages that Archductor repeats when it had to start a chat again."""
    spans = [found.span() for found in AROUND.finditer(message)]
    for tags in (SYSTEM, BLOCKS):
        begun = None
        for tag in tags.finditer(message):
            name = tag[tag.lastindex]
            if tag.lastindex < tags.groups:
                begun = begun or (name, tag.start())
            elif begun and begun[0] == name:
                spans.append((begun[1], tag.end()))
                begun = None
    again = message.find(RECOVERED_START)
    last = list(NEW_MESSAGE.finditer(message))
    if again >= 0 and last:
        spans.append((again, last[-1].end()))
    joined = []
    for start, end in sorted(spans):
        if joined and start <= joined[-1][1]:
            joined[-1][1] = max(end, joined[-1][1])
        else:
            joined.append([start, end])
    return joined


def typed(message):
    """The owner's own words in a message of theirs."""
    kept, at = [], 0
    for start, end in not_typed(message):
        kept.append(message[at:start])
        at = end
    return "\n".join([*kept, message[at:]])


def is_mixed(text, end, managers=()):
    """Whether text[:end] certainly holds words of the owner and of someone else, also inside the owner's message."""
    who = speakers(text, end, managers)
    return OWNER in who and (len(set(who)) > 1 or any(
        writer == OWNER and not_typed(text[words:border]) for start, words, border, writer in messages(text, managers) if start < end))


def named(text, start, end, managers=()):
    """text[start:end] with the writer in front of each message, and of each part of the owner's message that others wrote.
    A piece that begins inside such a part says whose it is."""
    segments = []  # (start, where its words begin, writer as shown)
    for begin, words, border, writer in messages(text, managers):
        head = "assistant: " if writer is None else "owner: " if writer == OWNER else f"{writer} (not the owner): "
        segments.append((begin, words, text[begin:text.index("]", begin) + 2] + head))
        for first, last in not_typed(text[words:border]) if writer == OWNER else ():
            segments.append((words + first, words + first, "\nnot written by the owner: "))
            if text[words + last:border].strip():
                segments.append((words + last, words + last, "\nowner: "))
    parts, at = [], start
    before = [segment for segment in segments if segment[0] < start]
    if before:
        parts.append("[goes on] " + re.sub(r"^\[[^\]]*\] ", "", before[-1][2]).lstrip())
        at = min(max(start, before[-1][1]), end)
    for begin, words, head in segments:
        if start <= begin < end:
            parts += [text[at:begin], head]
            at = min(words, end)
    return "".join(parts) + text[at:end]


def plain(text):
    return " ".join(re.findall(r"[\w'’]+", text.lower().replace("’", "'")))


def is_said(quote, said):
    """Whether the quote is in one of the owner's messages, whole words in the same order. Parts around "..." may be apart."""
    parts = [part for part in map(plain, re.split(r"\.\.\.|…", quote if isinstance(quote, str) else "")) if part]
    if not parts:
        return False
    for message in said:
        at = 0
        for part in parts:
            place = f" {message} ".find(f" {part} ", at)
            if place < 0 or len(part.split()) < FEW and (len(parts) > 1 or place):
                break
            at = place + len(part) + 1
        else:
            return True
    return False


def checked(facts, text, end, managers=(), known=lambda text: False):
    """The facts of a piece of a mixed text that ends at `end`. What is worded as the owner's rule or wish, without a quote that is
    really theirs, is credited to the conversation. It stays, and `known` facts of the owner stay theirs."""
    if not isinstance(facts, list):
        return facts
    before = [(text[begin:border], writer) for start, begin, border, writer in messages(text, managers) if start < end and writer]
    said = [plain(typed(words)) for words, writer in before if writer == OWNER]
    others = [name for words, writer in before for name in (
        [sender_name(found[1]) for found in SENDER.finditer(words)] if writer == OWNER else [writer]) if name not in (AUTOMATED, SUMMARY)]
    name = f"a conversation with {others[-1]}" if others else "a conversation with the owner's agent"

    def check(fact):
        if not isinstance(fact, dict) or not isinstance(fact.get("text"), str):
            return fact
        stated = fact["text"].strip()
        quote = fact.get("quote")
        if not is_will(stated) or is_said(quote, said) or known(stated):
            return fact
        return credit(fact, name, True)
    return [check(fact) for fact in facts]
