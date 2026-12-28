"""Embeddings and rank fusion for hybrid recall."""
import json
import math
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from itertools import permutations

import httpx
import numpy as np


class Embedder:
    """Calls an OpenAI-compatible `/embeddings` endpoint on the same base URL as the extractor."""

    def __init__(self, base_url, api_key, model, timeout=1.0, client=None):
        if not base_url or not model:
            raise ValueError("an embedder needs a base URL and a model")
        self.url = base_url.rstrip("/") + "/embeddings"
        self.api_key, self.model, self.timeout = api_key, model, timeout
        self.client = client or httpx.Client()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="embed")

    def __call__(self, texts, timeout=None):
        """Vectors for `texts`. `timeout` bounds the whole call, not just each network phase:
        a reply that trickles in is abandoned (its thread stops at the next chunk)."""
        limit = self.timeout if timeout is None else timeout
        return self.pool.submit(self._request, list(texts), limit).result(timeout=limit)

    def _request(self, texts, limit):
        deadline = time.monotonic() + limit
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        body = bytearray()
        with self.client.stream("POST", self.url, headers=headers, json={"model": self.model, "input": texts}, timeout=limit) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError("embedding took longer than its deadline")
        data = sorted(json.loads(body)["data"], key=lambda item: item["index"])
        if len(data) != len(texts):
            raise ValueError("embedding count does not match input count")
        return [item["embedding"] for item in data]


def normalized(vector):
    array = np.asarray(vector, dtype="<f4")
    norm = float(np.linalg.norm(array))
    return array / norm if norm else array


def rrf(rankings, k=60):
    """Reciprocal rank fusion: score = sum of 1 / (k + rank), rank starting at 1.

    Ties keep the order in which keys were first seen, earlier rankings first.
    """
    scores, first_seen = {}, {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            first_seen.setdefault(key, len(first_seen))
    return sorted(scores.items(), key=lambda item: (-item[1], first_seen[item[0]]))


PASSAGE_CHARS = 400
CLOSEST = 20  # facts each passage may propose
HEADER = re.compile(r"^(?:\[[^\]\n]*\] )?(?:user|assistant): ")


def words(text):
    return {word for word in re.findall(r"\w+", text.lower()) if len(word) > 2 or word.isdigit()}


def passages(text):
    """The text's lines without message headers, long ones split at whitespace."""
    found = []
    for line in text.splitlines():
        line = HEADER.sub("", line)
        while len(line) > PASSAGE_CHARS:
            cut = line.rfind(" ", 0, PASSAGE_CHARS)
            cut = cut if cut > 0 else PASSAGE_CHARS
            found.append(line[:cut])
            line = line[cut:]
        found.append(line)
    return list(dict.fromkeys(part for part in map(str.strip, found) if part))


def related(parts, texts, limit):
    """Indexes of the texts closest to any of the parts, each part's closest first, then each part's second, and so on.

    Closeness is the weight of the shared words, rare ones weighing more, relative to the text's own weight."""
    holding = defaultdict(list)
    for index, text in enumerate(texts):
        for word in words(text):
            holding[word].append(index)
    weight = {word: math.log(1 + len(texts) / len(indexes)) for word, indexes in holding.items()}
    size = [0.0] * len(texts)
    for word, indexes in holding.items():
        for index in indexes:
            size[index] += weight[word]
    rounds = defaultdict(dict)
    for part in parts:
        shared = Counter()
        for word in words(part):
            for index in holding.get(word, ()):
                shared[index] += weight[word]
        close = sorted(((total / math.sqrt(size[index]), -index) for index, total in shared.items()), reverse=True)[:CLOSEST]
        for place, (closeness, index) in enumerate(close):
            rounds[place][-index] = max(closeness, rounds[place].get(-index, 0))
    ordered = {}
    for place in sorted(rounds):
        for index, _ in sorted(rounds[place].items(), key=lambda item: (-item[1], item[0])):
            ordered.setdefault(index)
    # Texts that share no word come last, newest first, so a small memory is still shown whole.
    return list(ordered)[:limit] + [index for index in range(len(texts)) if index not in ordered][:max(0, limit - len(ordered))]


COMMON = frozenset("the and for with from that this which what when where who how does did has have had was were are its now not currently right".split())
CHANGE_WORDS = frozenset("a after also an and be been changed is it migrated move moved of or redone renewed replaced rewritten since still swapped switch switched the to updated upgraded".split())
SAME_THING = 0.6  # share of the shorter fact's words that the other one repeats


def newer_look_alikes(facts, said):
    """fact id -> ids of the newer facts among `facts` that say much the same."""
    found = {fact["id"]: [] for fact in facts}
    for old, new in permutations(facts, 2):
        mine, theirs = said[new["id"]], said[old["id"]]
        if (new["occurred_at"] or "")[:10] > (old["occurred_at"] or "")[:10] and len(mine & theirs) >= SAME_THING * min(len(mine), len(theirs)):
            found[old["id"]].append(new["id"])
    return found


def adds_a_number(new, old, asked):
    """Whether `new` adds a number that neither `old` nor the question has, as in "worker 3" or "PR 41".

    A number that takes the place of another one is a new value, such as a port or a version."""
    def numbers(found):
        return sum(any(character.isdigit() for character in word) for word in found)
    return numbers(new - old - asked) > numbers(old - new)


def adds_a_name(new, old):
    """Whether the text `new` puts words in front of or between those of `old`, as in "the staging API" for "the API".

    A new value takes the place of the old one and an explanation follows at the end, so neither counts."""
    before, after = [[word.strip(".-") for word in re.findall(r"[\w.-]+", text.lower())] for text in (old, new)]
    return any(kind == "insert" and start < len(before) and set(after[first:last]) - COMMON - CHANGE_WORDS
               for kind, start, _, first, last in SequenceMatcher(None, before, after, autojunk=False).get_opcodes())


def prefer_newer(query, facts):
    """Move a newer fact ahead of an older one about the same thing, if it matches the question at least as well.

    Only when it is the older one's single newer look-alike, not counting those that name another thing:
    several are a series of different things, not newer versions. Both stay, so a wrong guess here only
    changes the order."""
    texts = {fact["id"]: fact["text"] for fact in facts}
    asked, said = words(query) - COMMON, {fact["id"]: words(fact["text"]) - COMMON for fact in facts}
    newer, leads, ordered = newer_look_alikes(facts, said), {}, []
    for old, found in newer.items():
        same = [new for new in found if asked & said[old] <= said[new]
                and not adds_a_number(said[new], said[old], asked) and not adds_a_name(texts[new], texts[old])]
        leads[old] = same[0] if len(same) == 1 else None
    for fact in facts:
        place = next((index for index, other in enumerate(ordered) if leads[other["id"]] == fact["id"]), len(ordered))
        ordered.insert(place, fact)
    return ordered


class VectorIndex:
    """In-memory matrix of the current facts' vectors for one model, searched by dot product."""

    def __init__(self):
        # (key, snapshot), replaced as one value so concurrent searches never see a mix.
        self.state = (None, VectorSnapshot([], np.zeros((0, 0), dtype="<f4")))

    def load(self, memory, scope_id="private:owner"):
        try:
            key = memory.vector_state(scope_id=scope_id)
        except TypeError:  # Compatibility for tiny test doubles that predate scoped vectors.
            key = memory.vector_state()
        if key == self.state[0]:
            return self.state[1]
        model = key[-2] if len(key) > 4 else key[-1]
        try:
            rows = memory.vectors_for(model, scope_id=scope_id)
        except TypeError:
            rows = memory.vectors_for(model)
        matrix = np.vstack([np.frombuffer(blob, dtype="<f4") for _, blob in rows]) if rows else np.zeros((0, 0), dtype="<f4")
        snapshot = VectorSnapshot([fact_id for fact_id, _ in rows], matrix)
        self.state = (key, snapshot)
        return snapshot

    def search(self, vector, limit=50):
        return self.state[1].search(vector, limit)


class VectorSnapshot:
    def __init__(self, ids, matrix):
        self.ids = ids
        self.matrix = matrix

    def search(self, vector, limit=50):
        """Ids of facts with positive similarity to `vector`, most similar first."""
        if not self.ids:
            return []
        query = normalized(vector)
        if query.shape[0] != self.matrix.shape[1]:
            return []
        similarity = self.matrix @ query
        order = np.argsort(-similarity, kind="stable")[:limit]
        return [self.ids[i] for i in order if similarity[i] > 0]
