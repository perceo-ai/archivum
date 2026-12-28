"""Which waiting text is read next.

A person notices when what they just said is not known yet, so texts with typed messages go first. Texts that an agent
or the system started come after them, and turns that an automatic message started last. When more arrives than can be
read, that alone would leave the others waiting for good, so they keep a fixed share of the turns.
"""
from datetime import timedelta

from .automatic import is_automatic, is_from_agents
from .memory import DEFAULT_SCOPE
from .replacing import moment

TYPED, AGENT, AUTOMATIC = range(3)
# Once one of the other texts has waited this long, every third turn goes to them although typed ones are waiting.
OTHERS_WAIT = timedelta(hours=2)
TYPED_TURNS = 2
# Of the turns of the others, every sixth goes to an automatic turn that has waited that long, while agents' texts wait too.
AGENT_TURNS = 5
# How many turns other waiting texts of its group get before a long text that was begun goes on with its next piece.
# All long texts of a group share one such turn, so that many of them do not shut out short ones.
TEXTS_BETWEEN_PIECES = 5
# How many waiting texts of one chat are read in a row, ahead of older ones of other chats in its group. The model is
# faster at them (see known_facts.py), and the limit keeps a chat with many texts from holding up the others.
CHAT_TURNS = 5
# A text that still times out in the shortest pieces is left after this many failures in a row, about 13 hours,
# but only once the model has just answered another text: in an outage nothing is given up.
MAX_FAILURES = 20


def group(source):
    """Company texts, notes and everything that is not certainly from an agent or the system count as typed."""
    if source["scope_id"] != DEFAULT_SCOPE or source["kind"] != "session":
        return TYPED
    return AUTOMATIC if is_automatic(source["text"]) else AGENT if is_from_agents(source["text"]) else TYPED


def waiting_counts(sources):
    """How many texts of each group wait and when the oldest of them arrived. Never what they say."""
    arrived = {TYPED: [], AGENT: [], AUTOMATIC: []}
    for source in sources:
        arrived[group(source)].append(source["recorded_at"])
    return {name: {"waiting": len(arrived[which]), "oldest": min(arrived[which], default=None)}
            for name, which in (("typed", TYPED), ("agents", AGENT), ("automatic", AUTOMATIC))}


class ReadingOrder:
    """The turns of one round. Remembers whose turns there were, and recognises each text only once."""

    def __init__(self):
        self.groups, self.since_piece = {}, dict.fromkeys((TYPED, AGENT, AUTOMATIC), 0)
        self.typed_turns = self.agent_turns = 0
        self.chats = {}  # for each group the chat of its last new text and how many of that chat were read in a row

    def next(self, waiting, now):
        """The text to read a piece of now, from those `waiting`, oldest first."""
        # Texts at the retry limit come last, so that by then the others have shown whether the model answers at all.
        ready = [source for source in waiting if source["attempts"] < MAX_FAILURES - 1] or waiting
        texts = {TYPED: [], AGENT: [], AUTOMATIC: []}
        for source in ready:
            if source["id"] not in self.groups:
                self.groups[source["id"]] = group(source)
            texts[self.groups[source["id"]]].append(source)
        chosen = self._group(texts, now)
        self.typed_turns = self.typed_turns + 1 if chosen == TYPED else 0
        if chosen != TYPED:
            self.agent_turns = self.agent_turns + 1 if chosen == AGENT else 0
        source = texts[chosen][0]
        if source["processed"] and self.since_piece[chosen] < TEXTS_BETWEEN_PIECES:
            source = next((other for other in texts[chosen] if not other["processed"]), source)
        if not source["processed"]:
            source = self._same_chat(chosen, texts[chosen], source)
        self.since_piece[chosen] = 0 if source["processed"] else self.since_piece[chosen] + 1
        return source

    def _same_chat(self, which, texts, oldest):
        """The next new text of the chat read last, up to the limit; else the oldest one."""
        chat, turns = self.chats.get(which, (None, 0))
        source = oldest
        if chat and turns < CHAT_TURNS:
            source = next((text for text in texts if text["session_id"] == chat and not text["processed"]), oldest)
        # Counted on while the oldest text is of the same chat, so that it does not go ahead of the others again at once.
        self.chats[which] = (source["session_id"], turns + 1 if source["session_id"] == chat else 1)
        return source

    def _group(self, texts, now):
        def overdue(which):
            arrived = moment(texts[which][0]["recorded_at"]) if texts[which] else now
            return not arrived or now - arrived >= OTHERS_WAIT

        if texts[TYPED] and not (self.typed_turns >= TYPED_TURNS and (overdue(AGENT) or overdue(AUTOMATIC))):
            return TYPED
        if texts[AUTOMATIC] and (not texts[AGENT] or (self.agent_turns >= AGENT_TURNS and overdue(AUTOMATIC))):
            return AUTOMATIC
        return AGENT
