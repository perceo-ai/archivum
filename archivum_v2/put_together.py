"""Facts that the model filled up from facts it was shown, not from the text it read.

Filling in a name is wanted: "it moved to juniper" becomes "The tide app runs on juniper". But several details of
another known fact can also end up in a fact where they do not belong. Such a fact is stored, but hides no other."""
import re

from .extraction import COMMON_WORDS

WORD = re.compile(r"[a-z][a-z0-9_-]{3,}|\d[\d.,:]*\d|\d")
# Small numbers and years are often part of a date that the model worked out.
DATE = re.compile(r"\d|0\d|[12]\d|3[01]|20\d\d")
# A word is rare when at most this many current facts, or this share of them, have it.
RARE, RARE_SHARE = 3, 0.004


def words(text):
    return {word.strip(".,:") for word in WORD.findall(text.lower())}


def not_said(fact, said):
    """The words and numbers of a fact that the text does not have, also not with another ending."""
    said = said.lower()
    return {word for word in words(fact) if not (DATE.fullmatch(word) or word in said or not word[0].isdigit() and word[:max(4, len(word) - 3)] in said)}


def from_known(fact, said, known, is_rare):
    """Whether a number, or two rare words, of `fact` are not in the text `said` but in one of the `known` facts."""
    missing = {word for word in not_said(fact, said) if any(character.isdigit() for character in word) or word not in COMMON_WORDS and is_rare(word)}
    numbers = {word for word in missing if word[0].isdigit()}
    if not numbers and len(missing) < 2:
        return False
    return any(len(missing & words(other)) >= min(2, len(missing)) for other in known)
