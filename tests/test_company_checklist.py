"""Runs every command in the README's company sharing checklist, exactly as written.

Only the surroundings are synthetic: `uv` runs this test's own environment, the model provider is
a local fake, and HOME is a temporary directory.
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

import httpx

from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts
from company_world import ROOT, FakeProvider, checkout


def checklist():
    section = (ROOT / "README.md").read_text().split("## Company sharing switch-on checklist\n", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"(?ms)^ *```sh\n(.*?)^ *```", section)


class Shell:
    """One bash session, as a person working down the checklist would use."""

    def __init__(self, env, cwd):
        self.process = subprocess.Popen(["bash"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, cwd=cwd)
        self.run("set -euo pipefail")

    def run(self, block):
        self.process.stdin.write(f"{block}\necho; echo ::done\n")
        self.process.stdin.flush()
        output = []
        for line in self.process.stdout:
            if line == "::done\n":
                return "".join(output)
            output.append(line)
        raise AssertionError(f"failed:\n{block}\n{''.join(output)}")


def test_the_readme_checklist_works_as_written(tmp_path):
    home, tools = tmp_path / "home", tmp_path / "bin"
    home.mkdir(), tools.mkdir()
    uv = tools / "uv"
    uv.write_text(f'#!/bin/bash\n[ "$1" = sync ] && exit 0\nshift\ntool=$1; shift\nexec "{os.path.dirname(sys.executable)}/$tool" "$@"\n')
    uv.chmod(0o755)
    provider = FakeProvider(lambda source: [{"text": "Synthetic retry limit is 7", "topic": "project:queue:retry-limit", "subject": "shared"}])
    memory = Memory(tmp_path / "brain.sqlite")
    owner = memory.issue_client("owner", "owner")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(home), "PYTHONPATH": str(ROOT), "ARCHIVUM_DB": str(memory.path), "ARCHIVUM_PORT": str(port),
           "ARCHIVUM_LLM_BASE_URL": provider.url, "ARCHIVUM_LLM_API_KEY": "synthetic", "ARCHIVUM_LLM_MODEL": "synthetic",
           "ARCHIVUM_URL": f"http://127.0.0.1:{port}", "OWNER_TOKEN": owner["token"]}
    blocks = checklist()
    shell, server = Shell(env, tmp_path), None

    def following(marker):
        """Run the checklist down to and including the block containing `marker`; return its output."""
        nonlocal server
        while True:
            block = blocks.pop(0)
            if "uvicorn" in block:
                if server:
                    os.killpg(server.pid, signal.SIGTERM)
                    server.wait()
                server = subprocess.Popen(["bash", "-c", block], env=env, cwd=tmp_path, start_new_session=True)
                for _ in range(100):
                    try:
                        httpx.get(env["ARCHIVUM_URL"])
                        break
                    except httpx.HTTPError:
                        time.sleep(0.1)
                output = ""
            else:
                output = shell.run(block)
            if marker in block:
                return output

    def company(token, path="/v1/facts?q=retry"):
        return httpx.get(env["ARCHIVUM_URL"] + path, headers={"Authorization": f"Bearer {token}"})

    try:
        following("capture-pause")
        assert memory.company_capture_paused()
        issued = following("/v1/company/clients").splitlines()
        alice, bob = (json.loads(line) for line in issued if '"token"' in line)
        assert [memory.authenticate(client["token"])["scope_id"] for client in (alice, bob)] == ["company", "company"]
        assert len(memory.clients()) == 1, "the checklist must not create a private token"

        # The member's machine: use the hook commands the checklist installed and the settings it exports.
        shell.run(f"COMPANY_TOKEN={alice['token']}; CLIENT_ID={alice['id']}")
        following("ARCHIVUM_SCOPE=company")
        member = dict(line.split("=", 1) for line in shell.run("env").splitlines() if line.startswith("ARCHIVUM_"))
        hooks = json.loads((home / ".claude" / "settings.json").read_text())["hooks"]
        work = checkout(tmp_path / "work", f"git@{member['ARCHIVUM_REPO_ID'].replace('/', ':', 1)}.git")

        def session(name):
            transcript = tmp_path / f"{name}.jsonl"

            def event(kind, **fields):
                body = {"session_id": name, "transcript_path": str(transcript), "cwd": str(work), **fields}
                for group in hooks[kind]:
                    subprocess.run(group["hooks"][0]["command"], shell=True, input=json.dumps(body), text=True, check=True, env={**env, **member}, cwd=work, capture_output=True)

            event("SessionStart", source="startup")
            for text in ("first synthetic prompt", "second synthetic prompt"):
                event("UserPromptSubmit")
                record = {"type": "user", "message": {"role": "user", "content": f"{name}: {text}"}, "sessionId": name, "cwd": str(work),
                          "origin": {"kind": "human"}, "promptSource": "typed",
                          "timestamp": datetime.now(timezone.utc).isoformat()}
                with transcript.open("a") as stream:
                    stream.write(json.dumps(record) + "\n")
                event("Stop")

        stored = lambda: [source["text"].split("] ", 1)[1] for source in memory.sources(scope_id="company")]
        session("paused")
        assert stored() == []
        assert '"paused":false' in following('"paused":false')
        session("open")
        assert stored() == ["user: open: second synthetic prompt"]
        assert provider.requests == [], "company text reached the provider before it was approved"

        following("ARCHIVUM_COMPANY_PROVIDER_APPROVED=1")
        deadline = time.monotonic() + 10
        while not company(bob["token"]).json() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert "Synthetic retry limit is 7" in following("/v1/facts")
        assert company(owner["token"]).json() == []

        # Company search: only after each member agreed, and only for agents the owner approved.
        following("search_agreement agree")
        assert sorted(Transcripts(memory).agreements()) == ["alice", "bob"]
        following("ARCHIVUM_SEARCH_AUDIENCES=")
        following("ARCHIVUM_SESSION_SEARCH=1")
        member = dict(line.split("=", 1) for line in shell.run("env").splitlines() if line.startswith("ARCHIVUM_"))
        session("search")
        assert company(alice["token"], "/v1/search?q=synthetic").status_code == 403
        assert "search: second synthetic prompt" in following("/v1/search")
        assert company(bob["token"], "/v1/search?q=synthetic").status_code == 403
        following("search_agreement withdraw")
        assert company(alice["token"], "/v1/search?q=synthetic").json() == []

        following("/revoke")
        while blocks:
            following("")
        assert company(alice["token"]).status_code == 401
        assert company(bob["token"]).status_code == 401
        assert [mapping["canonical_host_owner_repo"] for mapping in memory.repo_mappings()] == ["github.com/hexera/project-b"]
        assert memory.company_capture_paused()
    finally:
        shell.process.kill()
        if server:
            os.killpg(server.pid, signal.SIGTERM)
            server.wait()


def test_members_are_told_to_keep_one_spool():
    section = (ROOT / "README.md").read_text().split("## Company sharing switch-on checklist\n", 1)[1].split("\n## ", 1)[0]
    assert "ARCHIVUM_SPOOL" in section


def test_every_company_setting_the_hooks_read_is_in_the_checklist():
    text = (ROOT / "README.md").read_text()
    used = set(re.findall(r'env\.get\("(ARCHIVUM_\w+)"', (ROOT / "archivum_v2" / "company_hook.py").read_text()))
    assert used <= set(re.findall(r"ARCHIVUM_\w+", text))
