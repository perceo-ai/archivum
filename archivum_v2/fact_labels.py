"""What kind of statement a fact is, as the model names it. Only the order of the facts in a brief depends on it."""

LABELS = ("rule", "decision", "event", "state", "progress")
FIRST = ("rule", "decision", "event")
EXTRA = 5  # rules, decisions and events that a brief shows beside the facts it would show anyway, where there is room

PROMPT = (
    "\nGive each fact c, its kind, one of these words: rule (a standing rule, wish, preference, permission or limit of anyone), "
    "decision (something chosen, approved, refused or planned, also for once), event (something that happened: it was changed, "
    "moved, deployed, deleted, broke, was found or repaired, or took place in someone's life), state (how something is, works or is "
    "set up), progress (only how far a piece of work is: open, waiting, in review, being tested, how many tests pass). "
    "When progress and another word both fit, use the other word. c changes nothing about which facts you write down."
)


def label_of(value):
    """One of LABELS, or None for anything else the model wrote."""
    value = value.strip().lower() if isinstance(value, str) else None
    return value if value in LABELS else None


def ordered(shown, more, labels, room, cost):
    """The facts a brief shows, in their order. All of `shown` stay, whatever their label.

    Rules, decisions and events come first and progress last; facts without a label stay between them. Up to EXTRA
    more rules, decisions and events are added from `more` while their `cost` fits into `room`."""
    added = []
    for fact in more:
        if len(added) < EXTRA and labels.get(fact["id"]) in FIRST and cost(fact) <= room:
            added.append(fact)
            room -= cost(fact)

    def place(fact):
        label = labels.get(fact["id"])
        return 0 if label in FIRST else 2 if label == "progress" else 1
    return sorted([*shown, *added], key=place)  # stable: within each group the order stays
