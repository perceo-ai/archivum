"""Private texts are answered in a short format. The code, not the model, decides what a label or a date may do."""
import json

import httpx
import pytest

from archivum_v2.api import process_pending
from archivum_v2.extraction import AUTOMATIC_RULE, COMPANY_PROMPT, COMPANY_REMINDER, PRIVATE_PROMPT, PROMPT, REMINDER, Extractor
from archivum_v2.memory import Memory

CHAT = "[2026-03-04T09:00:00.000Z] user: The tide app moved to juniper."
WATCH = ("[2026-03-04T09:00:00.000Z] user: [Archductor watch] Your monitored chats changed:\n"
         "- harbor · chat \"Tide\" (#12) finished its turn\n"
         "Read what happened (`archductor chat <workspace> --thread <id> --tail 20`), act if something needs nudging, and tell me briefly what matters.\n\n"
         "[2026-03-04T09:01:00.000Z] assistant: The import is fixed.")
SLATE = {"id": "a1", "text": "The tide app runs on slate.", "topic": "project:tide-app:machine", "occurred_at": "2026-02-01"}
BACKUP = {"id": "b2", "text": "Garden backups are kept for 14 days.", "topic": "project:garden:backup-retention", "occurred_at": None}


@pytest.fixture
def model(monkeypatch):
    """A model that answers with `model.facts` and keeps what it was asked."""
    class Model:
        facts, requests = [], []

        def __call__(self, text=CHAT, known=(SLATE, BACKUP), context=None):
            extract = Extractor("https://provider.example/v1", "test", "model")
            return (extract.with_context(context) if context else extract)(text, list(known))

        def asked(self):
            system, user = (message["content"] for message in self.requests[-1]["messages"])
            data, end = json.JSONDecoder().raw_decode(user)
            return system, data, user[end:].strip()

    model = Model()
    model.requests = []

    def post(url, **kwargs):
        model.requests.append(kwargs["json"])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"facts": model.facts})}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    return model


def moved(**fields):
    return {"f": "The tide app runs on juniper.", "t": "project:tide-app:machine", "d": "2026-03-04", **fields}


def test_known_facts_are_sent_with_labels_from_k1_and_without_empty_fields(model):
    model()
    system, data, after = model.asked()
    assert system == PRIVATE_PROMPT and after == REMINDER
    assert data == {"source": CHAT, "existing_facts": [
        {"id": "k1", "text": SLATE["text"], "topic": SLATE["topic"], "occurred_at": "2026-02-01"},
        {"id": "k2", "text": BACKUP["text"], "topic": BACKUP["topic"]}]}


def test_a_short_answer_becomes_a_whole_fact(model):
    model.facts = [moved(s="k1"), {"f": "The owner likes tea."}]
    assert model() == [
        {"text": "The tide app runs on juniper.", "topic": "project:tide-app:machine", "occurred_at": "2026-03-04", "supersedes": "a1"},
        {"text": "The owner likes tea.", "topic": None, "occurred_at": None, "supersedes": None}]


def test_the_example_label_names_no_fact(model):
    assert '"s":"k0"' in PRIVATE_PROMPT
    model.facts = [moved(s="k0")]
    assert model()[0]["supersedes"] is None


@pytest.mark.parametrize("label", ["k3", "a1", "1", 1, None, ["k1"], ""])
def test_anything_but_a_label_that_was_sent_replaces_nothing(model, label):
    model.facts = [moved(s=label)]
    assert model()[0]["supersedes"] is None


def test_a_replacement_needs_a_telling_word_in_common_with_the_fact_it_names(model):
    model.facts = [moved(s="k2"), {"f": "The owner now keeps two dogs.", "t": "owner:pets", "s": "k1"}]
    assert [fact["supersedes"] for fact in model()] == [None, None]
    assert [fact["text"] for fact in model()] == ["The tide app runs on juniper.", "The owner now keeps two dogs."]  # both are kept


def test_a_word_of_the_topic_counts_as_telling(model):
    model.facts = [{"f": "It runs on juniper.", "t": "project:tide-app:machine", "s": "k1"}]
    assert model()[0]["supersedes"] == "a1"


def test_common_words_and_numbers_are_not_telling(model):
    old = {"id": "c3", "text": "The owner uses a service with 14 projects.", "topic": None, "occurred_at": None}
    model.facts = [{"f": "The owner uses a tool with 14 projects.", "s": "k1"}]
    assert model(known=[old])[0]["supersedes"] is None


@pytest.mark.parametrize("day, stored", [
    ("2026-05-31", "2026-03-04"), ("2026-03-05T08:00:00Z", "2026-03-04"),  # still to come when it was said
    ("2026-03-04", "2026-03-04"), ("2026-01-27", "2026-01-27"), ("2026-09", None), (None, None)])
def test_a_day_still_to_come_is_not_the_day_of_the_fact(model, day, stored):
    model.facts = [{"f": "The tax report is due on 31 May.", "d": day}]
    assert model()[0]["occurred_at"] == stored


def test_the_last_day_of_the_text_counts_and_a_time_of_day_is_kept(model):
    two_days = CHAT + "\n\n[2026-03-06T10:00:00.000Z] user: The import runs again."
    model.facts = [{"f": "The import runs again.", "d": day} for day in ("2026-03-05", "2026-03-06T09:30:00Z", "2026-03-07")]
    assert [fact["occurred_at"] for fact in model(two_days)] == ["2026-03-05", "2026-03-06T09:30:00Z", "2026-03-06"]


def test_without_a_time_in_the_text_the_date_stays(model):
    model.facts = [{"f": "The flight is on 31 May.", "d": "2026-05-31"}]
    assert model("The flight is on 31 May 2026.")[0]["occurred_at"] == "2026-05-31"


@pytest.mark.parametrize("facts", [[{"text": "the old format"}], [{"f": " "}], [{"f": 7}], ["a fact"], "", {}])
def test_an_answer_in_another_form_fails_instead_of_losing_facts(model, facts):
    model.facts = facts
    with pytest.raises(ValueError):
        model()


def test_only_automatic_turns_are_told_what_is_routine(model):
    model(WATCH)
    assert model.asked()[0] == PRIVATE_PROMPT + AUTOMATIC_RULE
    model(CHAT)
    assert "Routine status" not in model.asked()[0]


def test_company_texts_and_other_people_keep_their_request_and_answer(model):
    model.facts = [{"text": "Tide runs on juniper.", "topic": "project:tide:machine", "subject": "shared", "occurred_at": "2026-05-31", "supersedes": "b2"}]
    known = [dict(SLATE), dict(BACKUP)]
    company = model(WATCH, known, {"scope_id": "company", "author_id": "alice"})
    system, data, after = model.asked()
    assert system.startswith(COMPANY_PROMPT.replace("AUTHOR", "alice")) and after == COMPANY_REMINDER.replace("AUTHOR", "alice")
    assert data["existing_facts"] == known and "Routine status" not in system
    assert company == [{"text": "Tide runs on juniper.", "topic": "project:tide:machine", "subject": None, "occurred_at": "2026-05-31", "supersedes": "b2"}]
    other = model(WATCH, known, {"scope_id": "private:alice", "author_id": "alice"})
    system, data, _ = model.asked()
    assert system.startswith(PROMPT) and data["existing_facts"] == known and other[0]["supersedes"] == "b2"


def test_a_replacement_still_needs_the_second_question(model, tmp_path, monkeypatch):
    """The live reading code end to end: the label leads to the right old fact, and only a clear yes hides it."""
    for answer in (True, False):
        memory = Memory(tmp_path / f"{answer}.sqlite")
        memory.apply(memory.capture("claude", "old", "[2026-02-01T09:00:00.000Z] user: It runs on slate."),
                     [{"text": SLATE["text"], "topic": SLATE["topic"], "occurred_at": "2026-02-01"}])
        memory.capture("claude", "new", CHAT)
        model.facts = [moved(s="k1")]
        monkeypatch.setattr(Extractor, "confirm", lambda self, pairs: ["The app moved." if answer else None for _ in pairs])
        process_pending(memory, Extractor("https://provider.example/v1", "test", "model"))
        assert memory.pending() == []
        current = {fact["text"] for fact in memory.candidates("tide app juniper slate")}
        assert current == {"The tide app runs on juniper."} | (set() if answer else {SLATE["text"]})
