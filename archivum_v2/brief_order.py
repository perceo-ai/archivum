"""Which facts a brief shows first. Nothing is deleted or hidden elsewhere: recall still finds every fact.

Plain progress talk ("Orchard PR #93 is pushed, all 412 tests pass") comes after all other facts, and a fact that is
written twice is shown once. Both hold only for what is known here: one other word, and a fact keeps its own place."""
import re

INFORMED = re.compile(r"The owner was (?:informed|notified)(?: on \d{4}-\d\d-\d\d)? that ")
NAMES = r"((?:[A-Z][\w-]* ){1,3})"
# The name of a project, only where it can be nothing else.
NAMED = re.compile(rf"\b(?:[Tt]he owner's project|project) {NAMES}|{NAMES}(?=(?:PRs?|pull requests?) #\d|chat\b)|\b(?:for|in) (?:the )?{NAMES}(?=project\b)")
REQUEST = r"\b(?:PRs?|[Pp]ull requests?) #\d+(?:(?:, and|,| and) #\d+)*(?![\w.]*\w)"
# What can be said about how far work is, each with the word that stands for it in WORDS.
PARTS = [(re.compile(pattern), f" {word} ") for pattern, word in (
    (r"(?:,? (?:as of|on|at))? \d{4}-\d\d-\d\d(?:T[\d:.]+Z?)?(?: at \d\d:\d\d(?: UTC)?)?(?![\w-])", "<date>"),
    (REQUEST, "<request>"),
    (r"\b(?:at |as )?commit [0-9a-f]{7,40}\b", "<commit>"),
    (r"\b(?:is|are|has|have)(?: still)? not(?: yet)?(?: been)? (?:merged|deployed)(?:,? (?:or|and|nor) (?:merged|deployed))?(?: yet)?\b", "<state>"),
    (r"\b(?:waiting for|awaiting) (?:(?:the|a|an|its|the owner's) )?(?:approval|review|CI|checks)(?: (?:before merging|to merge|to be merged))?\b", "<state>"),
    (r"\bready for review\b|\b(?:needs|needed|is waiting for) a rebase\b|\b(?:in|under) review\b|\bin progress\b|\bfinished its turn\b", "<state>"),
    (r"\b(?:the |a |its )?review (?:of|for) (?=<request>|\s)", "review "),
)]
COUNT = re.compile(r"\b(?:(\d[\d,]*) (?:of|out of) (?:the )?)?(\d[\d,]*) (?:tests|checks)\b")
STATE = set("pass passes passed passing green running finished pushed merged rebased open draft pending <state>".split())
WORDS = STATE | set("""<date> <request> <commit> <count> a again all an and are as at been both but chat ci currently for had has have in is it its now of on
    project review still test tests that the their they was were which while with yet checks""".split())
# Without a number, only words like these tell a state of today from how a project works.
TODAY = {"<date>", "now", "still", "currently", "yet"}
ASKED = re.compile(rf"{REQUEST}|\b(?:CI|tests?|checks?|status|progress|merged|pushed|reviews?)\b", re.IGNORECASE)


def is_progress(text, topic=None):
    """Whether a fact says nothing but how far a pull request, a test run or a chat is. In doubt it does not."""
    text = INFORMED.sub("", text.strip(), count=1).removesuffix(".")
    kind, _, rest = (topic if isinstance(topic, str) else "").partition(":")
    if kind in ("owner", "person"):
        return False
    names = set(re.findall(r"\w+", rest.partition(":")[0].lower())) if kind == "project" else set()
    for found in NAMED.finditer(text):
        names |= set(re.findall(r"\w+", (found[1] or found[2] or found[3]).lower()))
    text = re.sub(r"\b[Tt]he owner's project ", "", f" {text}")
    if any(passed and passed != whole or not int(whole.replace(",", "")) for passed, whole in COUNT.findall(text)):
        return False  # some tests did not pass
    text = COUNT.sub(" <count> ", text)
    for pattern, word in PARTS:
        text = pattern.sub(word, text)
    said = [word for word in re.split(r"[\s,;:()]+|\.(?=\s)|'s(?=\s)|(?<=\w)-(?=\w)", text.lower()) if word]
    known = set(said)
    if any(word not in WORDS and word not in names for word in said) or not known & STATE:
        return False
    if said[0] in STATE:
        return False  # "Open PR #12 on Monday" is an order or a plan
    if "review" in known and known & {"pass", "passes", "passed", "finished", "green"}:
        return False  # a review's result can count as an approval
    return bool(known & {"<request>", "<count>"} or known & {"ci", "tests", "checks", "chat"} and known & TODAY or "chat" in known and "<state>" in known)


# The numbered parts of one thing, such as "work package WP-01" and "work package WP-02".
LABEL = re.compile(r"\b((?:work package|step|phase|milestone|chapter|section|lesson) )((?:[A-Z]{1,4}-)?\d+)\b(?![.:]\d)")


def wording(fact):
    """What two facts must have in common to be the same: every word and sign in order except articles, and the date."""
    text = LABEL.sub(r"\1<number>", fact["text"].strip())
    words = [word.rstrip(",;:") for word in text.removesuffix(".").split()]
    words = [word for word in words if word.lower() not in ("a", "an", "the")]
    return " ".join(words[:1]).lower(), *words[1:], fact.get("occurred_at"), fact.get("status")


def ordered(facts, query=""):
    """(fact, labels) in the order a brief shows them. `labels` are the numbered parts of which facts left out say the same.

    Within each half the order stays. Someone who asks about pull requests or tests gets them where recall put them."""
    asked = " " in query.strip() and ASKED.search(query)  # the hook sends only a folder's name

    def record(fact):
        return fact.get("kind") in ("problem", "fix")
    late = [not asked and not record(fact) and is_progress(fact["text"], fact.get("topic")) for fact in facts]
    shown, places = [], {}
    for fact in [fact for fact, last in zip(facts, late) if not last] + [fact for fact, last in zip(facts, late) if last]:
        labels = [number for _, number in LABEL.findall(fact["text"])]
        # With two numbers in it, such as "WP-01 before WP-02", only the very same fact says the same.
        key = (fact["id"],) if record(fact) else (wording(fact), tuple(labels) if len(labels) > 1 else len(labels))
        if key not in places:
            places[key] = len(shown)
            shown.append((fact, []))
        elif labels:
            first, others = shown[places[key]]
            others.extend(label for label in labels if label not in others and label not in [number for _, number in LABEL.findall(first["text"])])
    return shown
