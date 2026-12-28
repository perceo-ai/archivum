import json
import os
import shutil
import subprocess
import sys

from private_baseline import materialize_private_baseline


def run_probe(root, tmp_path):
    code = r'''
import json
import sys
import httpx
from pathlib import Path

from archivum_v2.api import process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.hooks import Spool, capture_all
from archivum_v2.memory import Memory

base = Path(sys.argv[1])
out = {}

requests = []
def post(url, **kwargs):
    requests.append(kwargs["json"])
    return httpx.Response(200, json={"choices": [{"message": {"content": '{"facts": []}'}}]}, request=httpx.Request("POST", url))
httpx.post = post
prompt_memory = Memory(base / "prompt.sqlite")
prompt_memory.capture("codex", "session", "I prefer unchanged private prompts", author_id="owner")
process_pending(prompt_memory, Extractor("https://provider.example/v1", "test", "model"))
message = requests[0]["messages"][1]["content"]
payload, end = json.JSONDecoder().raw_decode(message)
out["prompt"] = {
    "system": requests[0]["messages"][0]["content"],
    "payload": payload,
    "tail": message[end:].strip(),
}

dedup = Memory(base / "dedup.sqlite")
one = dedup.capture("manual", "one", "one")
two = dedup.capture("manual", "two", "two")
three = dedup.capture("manual", "three", "three")
dedup.apply(one, [{"text": "The owner keeps one duplicate", "topic": "owner:first"}])
dedup.apply(two, [{"text": "The owner keeps one duplicate", "topic": "project:other:first"}])
dedup.apply(three, [{"text": "The owner keeps one duplicate", "topic": None}])
old = dedup.capture("manual", "old", "old")
new = dedup.capture("manual", "new", "new")
dedup.apply(old, [{"text": "The owner uses vim", "topic": "owner:editor", "occurred_at": "2026-01-01"}])
dedup.apply(new, [{"text": "The owner uses vim", "topic": "project:tools:editor", "occurred_at": "2026-02-01"}])
out["dedup"] = {
    "duplicate_texts": [fact["text"] for fact in dedup.recall("duplicate")],
    "vim": [(fact["text"], fact["topic"]) for fact in dedup.recall("vim")],
}

transcript = base / "session.jsonl"
transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "private capture phrase"}}) + "\n")
spool = Spool(base / "spool.sqlite")
capture_all(spool, "claude", "session", transcript, "http://127.0.0.1:1")
out["capture"] = [item["text"] for item in spool.pending("http://127.0.0.1:1")]

recall = Memory(base / "recall.sqlite")
private = recall.capture("manual", "private", "private")
recall.apply(private, [{"text": "Private recall phrase is moonstone", "topic": "project:private:phrase"}])
company = recall.capture("manual", "company", "company", scope_id="company")
recall.apply(company, [{"text": "Company recall phrase is sunstone", "topic": "project:company:phrase"}], scope_id="company")
out["recall"] = {
    "private": [fact["text"] for fact in recall.recall("phrase")],
    "company_query_from_private": [fact["text"] for fact in recall.recall("sunstone")],
}

scored = Memory(base / "scores.sqlite")
score_source = scored.capture("manual", "score", "score")
scored.apply(score_source, [
    {"text": "Archive search ranks banana apple pear", "topic": "project:search:fruit"},
    {"text": "Archive search ranks banana apple", "topic": "project:search:banana"},
    {"text": "Archive search ranks pear only", "topic": "project:search:pear"},
])
out["recall_scores"] = [
    (fact["text"], fact["score"]) for fact in scored.recall("banana apple", limit=5)
]

pause_spool = Spool(base / "pause-spool.sqlite")
paused = base / "paused.jsonl"
paused.write_text("")
capture_all(pause_spool, "claude", "paused", paused, "http://127.0.0.1:1", enabled=False)
paused.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "paused private text"}}) + "\n")
capture_all(pause_spool, "claude", "paused", paused, "http://127.0.0.1:1", enabled=False)
with paused.open("a") as stream:
    stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "unpaused private text"}}) + "\n")
capture_all(pause_spool, "claude", "paused", paused, "http://127.0.0.1:1")
out["pausing"] = [item["text"] for item in pause_spool.pending("http://127.0.0.1:1")]

print(json.dumps(out, sort_keys=True))
'''
    env = {**os.environ, "PYTHONPATH": str(root)}
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "run")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def seed_baseline_database(root, database_path):
    code = r'''
import sys
from archivum_v2.memory import Memory

memory = Memory(sys.argv[1])
source = memory.capture("manual", "upgrade-source", "private upgrade seed")
memory.apply(source, [
    {"text": "Private upgrade alpha setting is enabled", "topic": "project:upgrade:alpha"},
    {"text": "Private upgrade beta setting uses sqlite", "topic": "project:upgrade:beta"},
])
'''
    subprocess.run(
        [sys.executable, "-c", code, str(database_path)],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        check=True,
    )


def snapshot_private_database(root, database_path):
    code = r'''
import json
import sys
from archivum_v2.memory import Memory

memory = Memory(sys.argv[1])
out = {
    "history": [(fact["text"], fact["topic"]) for fact in memory.history()],
    "recall": [(fact["text"], fact["score"]) for fact in memory.recall("upgrade setting", limit=5)],
    "sources": [(source["agent"], source["external_id"], source["text"], source["status"]) for source in memory.sources()],
}
print(json.dumps(out, sort_keys=True))
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(database_path)],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_private_prompt_dedup_capture_pause_and_recall_match_pinned_baseline(tmp_path):
    baseline = run_probe(materialize_private_baseline(tmp_path), tmp_path / "baseline-run")
    current = run_probe(os.getcwd(), tmp_path / "current-run")

    # The prompt's rule for replacing a fact was changed on purpose; everything before it is as pinned.
    old_prompt, new_prompt = baseline["prompt"].pop("system"), current["prompt"].pop("system")
    before = old_prompt[: old_prompt.index("Only supersede when")]
    assert new_prompt.startswith(before + "Set supersedes when")
    assert current == baseline


def test_upgrading_existing_private_database_matches_pinned_baseline(tmp_path):
    baseline_root = materialize_private_baseline(tmp_path)
    baseline_database = tmp_path / "baseline.sqlite"
    upgraded_database = tmp_path / "upgraded.sqlite"
    seed_baseline_database(baseline_root, baseline_database)
    shutil.copy2(baseline_database, upgraded_database)

    before_upgrade = snapshot_private_database(baseline_root, baseline_database)
    after_upgrade = snapshot_private_database(os.getcwd(), upgraded_database)

    # How named entities count was changed on purpose, which moves scores; the facts and their order are as pinned.
    for snapshot in (before_upgrade, after_upgrade):
        snapshot["recall"] = [text for text, _ in snapshot["recall"]]
    assert after_upgrade == before_upgrade
