import json
import os
import subprocess
import sys
import tarfile


def materialize_main(tmp_path):
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "origin/main"],
        check=True,
        capture_output=True,
        cwd=os.getcwd(),
    ).stdout
    root = tmp_path / "main"
    root.mkdir()
    tar_path = tmp_path / "main.tar"
    tar_path.write_bytes(archive)
    with tarfile.open(tar_path) as tar:
        tar.extractall(root, filter="data")
    return root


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


def test_private_prompt_dedup_capture_and_recall_match_main(tmp_path):
    main = run_probe(materialize_main(tmp_path), tmp_path / "main-run")
    current = run_probe(os.getcwd(), tmp_path / "current-run")

    assert current == main
