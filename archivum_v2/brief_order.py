"""Which facts a brief shows first. Nothing is deleted or hidden elsewhere: recall still finds every fact.

Facts that are mostly progress talk ("PR #93 is pushed, 412 tests pass") come after all others, and a fact that
says nothing new is left out next to the one that says it."""
import re

COUNT = r"\d[\d,]*(?: (?:of|out of) (?:the )?\d[\d,]*)? (?:\w+ )?(?:tests?|checks?)\b"
UNMERGED = r"\bnot (?:yet )?(?:been )?(?:merged|deployed|released)(?:,? (?:or|and|nor) (?:merged|deployed|released))*(?: yet)?\b"
# What only tells how far work is. Each find counts as its number of words.
PROGRESS = re.compile("|".join((
    COUNT, UNMERGED,
    r"\b(?:PRs?|pull requests?) #\d+(?:(?:, and|,| and) #\d+)*", r"\b(?:at |as )?(?:commit )?\b(?=[a-f]*\d)[0-9a-f]{7,40}\b",
    r"\b(?:waiting|waits?|awaiting|pending)(?: (?:for|on))?(?: (?:the|its|their|a|an))?(?: owner's)?(?: (?:approval|review|merge|CI|checks|input|answer|reply))?\b",
    r"\bready (?:for review|to merge|to be merged)\b", r"\b(?:in|under|being) (?:review|progress)\b|\bbeing reviewed\b", r"\breview(?:ed)?\b", r"\bneed(?:s|ed)? a rebase\b",
    r"\bfinished (?:its|their|the) turn\b", r"\bstill (?:running|working|open)\b", r"\bnothing (?:has )?(?:changed|new)\b", r"\bup to date\b",
    r"\b(?:CI|tests?|checks?|green|pass(?:es|ed|ing)?|running|finished|pushed|merged|rebased|draft|branch|commits?|status|progress)\b",
)), re.IGNORECASE)
# Rules, wishes, decisions, approvals and events are never mostly progress talk, whatever else is in the fact.
MATTERS = re.compile(
    r"\b(?:rules?|always|never|must|may|should|has to|have to|needs? to|only|unless|without asking|wants?|prefer\w*|requir\w+|expects?|allow\w*|forbid\w*|forbade|prohibit\w*|permi\w+|"
    r"authori[sz]\w+|approv(?:ed|es|e)|agreed|accepted|reject\w+|declin\w+|decid\w+|decision|chose\w*|instead of|rather than|switched|moved|replaced|"
    r"deployed|deploys|went live|is live|released|installed|upgraded|deleted?|removed|restored|revoked|lost|broke\w*|down|outage|expired|renewed|"
    r"fail\w*|crash\w*|leak\w*|bugs?|because|caused?|due to|found|discovered|fixe[sd]|refuses)\b", re.IGNORECASE)
REPORTED = re.compile(r"^(?:The owner|The agent|\w+) (?:was (?:informed|notified|told)|reported|confirmed)(?: on \d{4}-\d\d-\d\d)? that ")
SMALL = set("""a an and are as at be been being both but by for from had has have in is it its of on or so than that the their them they this to was were which
    while with now also all owner owner's project project's agent agent's""".split())
WORD = re.compile(r"[\w#./~-]*\w")
DATE = re.compile(r"(?:\b(?:as of|on|since) )?\b\d{4}-\d\d-\d\d(?:T[\d:.]+Z?)?\b")
MOSTLY = 0.5


def is_mostly_progress(text):
    """Whether at least half of what a fact says is how far some work is."""
    text = REPORTED.sub("", text)
    if MATTERS.search(re.sub(UNMERGED, "", text)):
        return False

    def content(part):
        return [word for word in WORD.findall(part.lower()) if word not in SMALL]
    text = DATE.sub(" ", text)
    whole = len(content(text))
    return bool(whole) and 1 - len(content(PROGRESS.sub(" ", text))) / whole >= MOSTLY


# Numbered parts of one thing, such as WP-01 and WP-02.
LABEL = re.compile(r"\b[A-Za-z]+-\d+\b")
# Two ways to say the same: "wants" and "prefers", "must" and "has to".
SAME = [(re.compile(pattern), word) for pattern, word in (
    (r"\bthe owner (?:wants|prefers|would like|requires)(?: that)?\b", "wish"), (r"\bthe owner (?:has|gave|set) an? (?:standing )?rule that\b", "wish"),
    (r"\b(?:must|has to|have to|needs? to|should)\b", "must"), (r"\bmust not\b", "never"), (r"\b(?:doesn't|does not|do not|don't)\b", "not"))]
# With one of these the shown fact may hold for less than the other one, or be only someone's report of it.
LIMITS = set("according not never no none only unless except if when until without after before must may".split())
FEWEST, SHARE = 4, 0.8


def meaning(text):
    """The words of a fact that carry its meaning, in order, without the labels of numbered parts."""
    text = LABEL.sub(" ", text).lower()
    for pattern, word in SAME:
        text = pattern.sub(word, text)
    return [word for word in WORD.findall(text) if word not in SMALL]


def says_nothing_new(words, shown):
    """Whether a fact has no word that the shown one lacks, in the same order, and the shown one no further limit."""
    if len(set(words)) < FEWEST or len(words) < SHARE * len(shown):
        return False
    rest = iter(shown)
    if not all(word in rest for word in words):
        return False
    return not LIMITS & (set(shown) - set(words))


def ordered(facts, query=""):
    """(fact, labels) in the order a brief shows them. `labels` are the numbered parts of which facts left out say the same.

    Within each half the order stays. Someone who asks about pull requests or tests gets them where recall put them."""
    asked = " " in query.strip() and bool(PROGRESS.search(query))  # the hook sends only a folder's name
    last = [not asked and fact.get("kind") not in ("problem", "fix") and is_mostly_progress(fact["text"]) for fact in facts]
    shown = []
    for fact in [fact for fact, late in zip(facts, last) if not late] + [fact for fact, late in zip(facts, last) if late]:
        words, own = meaning(fact["text"]), LABEL.findall(fact["text"])
        same = None
        if fact.get("kind") not in ("problem", "fix"):
            same = next((one for one in shown if says_nothing_new(words, one[1]) and (own == one[2] or len(own) == len(one[2]) == 1)), None)
        if not same:
            shown.append((fact, words if fact.get("kind") not in ("problem", "fix") else [], own, []))
        else:
            same[3].extend(label for label in own if label not in same[2] and label not in same[3])
    return [(fact, labels) for fact, _, _, labels in shown]
