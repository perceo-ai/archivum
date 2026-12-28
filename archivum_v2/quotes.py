"""Conversations in which the owner and others speak: the model sees who wrote each message, and a rule, wish or
decision counts as the owner's only with words of theirs that the code finds in one of their messages."""
import re
from bisect import bisect_right

from .replacing import STAMP
from .speakers import AUTOMATED, OWNER, SUMMARY, SYSTEM, credit, is_will, speaker, speakers
from .automatic import without_blocks

PROMPT = (
    "\nSeveral people or programs write in this source. Each message begins with who wrote it. Only a message that begins with \"owner:\" "
    "holds the owner's words, but not what is quoted or pasted into it from others. A rule, wish, decision or approval belongs to who stated it: "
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


def is_mixed(text, end, managers=()):
    """Whether text[:end] certainly holds words of the owner and of someone else, or system text inside the owner's message."""
    who = speakers(text, end, managers)
    return OWNER in who and (len(set(who)) > 1 or any(
        writer == OWNER and without_blocks(SYSTEM, text[begin:border])[1] for start, begin, border, writer in messages(text, managers) if start < end))


def named(text, start, end, managers=()):
    """text[start:end] with the writer in front of each message. A piece that begins inside a message says whose it is."""
    def head(writer):
        return "assistant: " if writer is None else "owner: " if writer == OWNER else f"{writer} (not the owner): "
    parts, at = [], start
    all_messages = messages(text, managers)
    first = bisect_right([message[0] for message in all_messages], start) - 1
    if first >= 0 and all_messages[first][0] < start:
        parts.append(f"[goes on] {head(all_messages[first][3])}")
    for begin, words, _, writer in all_messages:
        if start <= begin < end:
            stamp = text[begin:text.index("]", begin) + 2]
            parts += [text[at:begin], stamp, head(writer)]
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
    said = [plain(without_blocks(SYSTEM, words)[0]) for words, writer in before if writer == OWNER]
    others = [writer for _, writer in before if writer not in (OWNER, AUTOMATED, SUMMARY)]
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
