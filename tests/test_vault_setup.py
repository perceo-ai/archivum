"""Runs every command in docs/v2/vault-setup.md, exactly as written and in order.

Only the surroundings are synthetic: HOME is a temporary folder, `gh` creates a local bare
repository, and `uv` runs this test's own environment. The reader copies the values the guide
names (tokens and IDs) from one step's output to the next, as a person would.
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from archivum_v2.api import create_app
from archivum_v2.memory import Memory

ROOT = Path(__file__).parents[1]
GUIDE = ROOT / "docs" / "v2" / "vault-setup.md"
GH = """#!/bin/bash
# gh repo create NAME --private --source DIR --push
[ "$1 $2 $4 $5 $7" = "repo create --private --source --push" ] || { echo "unexpected: gh $*" >&2; exit 1; }
git init -q --bare -b main "$HOME/remote.git" && git -C "$6" remote add origin "$HOME/remote.git" && git -C "$6" push -q -u origin HEAD
"""


class Shell:
    """One bash session, as a person working down the guide would use."""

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


@pytest.fixture
def guide(tmp_path):
    home, tools = tmp_path / "home", tmp_path / "bin"
    home.mkdir(), tools.mkdir()
    (tools / "gh").write_text(GH)
    (tools / "uv").write_text(f'#!/bin/bash\nshift\ntool=$1; shift\nexec "{os.path.dirname(sys.executable)}/$tool" "$@"\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    memory = Memory(tmp_path / "brain.sqlite")
    owner = memory.issue_client("owner", "owner")["token"]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(home), "ARCHIVUM_DB": str(memory.path), "ARCHIVUM_PORT": str(port),
           "ARCHIVUM_LLM_BASE_URL": "http://127.0.0.1:1/v1", "ARCHIVUM_LLM_API_KEY": "synthetic", "ARCHIVUM_LLM_MODEL": "synthetic",
           "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "Alice", "GIT_AUTHOR_EMAIL": "alice@example.invalid", "GIT_COMMITTER_NAME": "Alice",
           "GIT_COMMITTER_EMAIL": "alice@example.invalid", "GIT_PAGER": "cat",
           "ARCHIVUM_URL": f"http://127.0.0.1:{port}", "OWNER_TOKEN": owner, "ORG": "example-org"}
    blocks = re.findall(r"(?ms)^ *```sh\n(.*?)^ *```", GUIDE.read_text())
    shell, servers = Shell(env, ROOT), []

    def through(marker):
        """Run the guide down to and including the block with `marker`; return that block's output."""
        while blocks:
            block = blocks.pop(0)
            if "uvicorn" in block:
                servers.append(subprocess.Popen(["bash", "-c", block], env=env, cwd=ROOT, start_new_session=True))
                for _ in range(200):
                    try:
                        httpx.get(env["ARCHIVUM_URL"])
                        break
                    except httpx.HTTPError:
                        time.sleep(0.05)
                output = ""
            else:
                output = shell.run(block)
            if marker in block:
                return output
        raise AssertionError(f"the guide has no further step with {marker}")

    yield SimpleNamespace(memory=memory, through=through, blocks=blocks, say=lambda **values: shell.run("; ".join(f"{name}={value}" for name, value in values.items())),
                          vault=home / "hexera-brain", remote=home / "remote.git", owner=owner,
                          get=lambda path, token: httpx.get(env["ARCHIVUM_URL"] + path, headers={"Authorization": f"Bearer {token}"}))
    shell.process.kill()
    for server in servers:
        os.killpg(server.pid, signal.SIGTERM)
        server.wait()


def set_up_and_sync(guide):
    """Steps 1 to 5, with one page written between the first commit and the sync."""
    guide.through("gh repo create")
    (guide.vault / "projects" / "billing.md").write_text("# Billing\n\nThe billing project retries invoices.\n")
    subprocess.run(["git", "-C", str(guide.vault), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(guide.vault), "-c", "user.name=A", "-c", "user.email=a@example.invalid", "commit", "-qm", "Add billing"], check=True)
    token = guide.through("archivum_v2.vault company").strip().splitlines()[-1]
    guide.say(SYNC_TOKEN=token)
    synced = guide.through("sync_vault.py")
    assert "Would sync hexera-brain (company)" in synced and "\nSynced hexera-brain (company)" in synced and "1 updated" in synced
    return token


def test_the_steps_up_to_the_first_sync_work_as_written(guide):
    token = set_up_and_sync(guide)
    assert [client["label"] for client in guide.memory.clients("company")] == ["vault sync: hexera-brain"]
    assert guide.get("/v1/pages?q=invoices", token).status_code == 403
    assert guide.get("/v1/pages?q=invoices", guide.owner).status_code == 404  # the private vault stays off


def has_company_clients(tmp_path_factory):
    app = create_app(Memory(tmp_path_factory.mktemp("routes") / "brain.sqlite"), lambda text, candidates: [], worker=False)
    return any(getattr(route, "path", "") == "/v1/company/clients" for route in app.routes)


def test_every_step_works_as_written(guide, tmp_path_factory):
    if not has_company_clients(tmp_path_factory):
        pytest.skip("steps 6 onwards need POST /v1/company/clients, which arrives with the company owner controls (#118)")
    set_up_and_sync(guide)

    issued = json.loads(guide.through("alice laptop"))
    assert guide.get("/v1/pages?q=project", issued["token"]).status_code == 403
    guide.say(CLIENT_ID=issued["id"], COMPANY_TOKEN=issued["token"])
    assert "retries invoices" in guide.through("/v1/pages?q=project")

    source = guide.memory.capture("test", "one", "synthetic", scope_id="company", author_id="alice")
    guide.memory.apply(source, [{"text": "The office is in Austin", "kind": "fact"}])
    exporter = json.loads(guide.through("vault export"))
    guide.say(EXPORT_ID=exporter["id"], EXPORT_TOKEN=exporter["token"])
    assert "+- The office is in Austin (alice, " in guide.through("export_vault.py")
    guide.through("Update generated summaries")
    pushed = subprocess.run(["git", "-C", str(guide.remote), "show", "main:_generated/company.md"], capture_output=True, text=True, check=True).stdout
    assert "The office is in Austin" in pushed

    assert "may sync owner-notes into private:owner" in guide.through("private:owner")
    listed = guide.through("/revoke")
    assert "vault sync: hexera-brain" in listed and "vault export" in listed and '"token"' not in listed
    assert guide.get("/v1/pages?q=project", issued["token"]).status_code == 401
    assert guide.get("/v1/vault/export", exporter["token"]).status_code == 200
    assert not guide.blocks, "every command in the guide was run"
    assert [client["label"] for client in guide.memory.clients()] == ["owner", "vault sync: owner-notes"], "no private token was issued by mistake"
