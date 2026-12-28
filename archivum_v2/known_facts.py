"""Which known facts the model is shown with a text.

The model server keeps what it has worked out about the beginning of a request and goes on from there when the next one
begins alike. So the texts of a chat, read one after the other, get the list of the text before, unchanged, with the
facts that are new to it at the end.
"""
from .memory import DEFAULT_SCOPE

# A list that would grow longer than this starts afresh with the facts closest to the text.
KNOWN_LIMIT = 60


class KnownFacts:
    """The lists of one round, a separate one for each private chat."""

    def __init__(self, memory):
        self.memory, self.shown = memory, {}

    def for_piece(self, source, piece):
        scope_id, chat = source["scope_id"], source["session_id"]
        closest = self.memory.candidates(piece, scope_id=scope_id)
        if scope_id != DEFAULT_SCOPE or not chat:
            return closest
        # Looked up again each time: a fact replaced, corrected or deleted since the last text must not be shown.
        before = self.shown.get(chat, [])
        still = self.memory.still_known(before, scope_id=scope_id)
        facts = [still[fact_id] for fact_id in before if fact_id in still]
        facts += [fact for fact in closest if fact["id"] not in still]
        if len(facts) > KNOWN_LIMIT:
            facts = closest
        self.shown[chat] = [fact["id"] for fact in facts]
        return facts
