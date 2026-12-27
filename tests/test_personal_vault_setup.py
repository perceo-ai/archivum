"""Runs every `sh` command in docs/v2/personal-vault-setup.md, as written and in order.

GitHub, SSH and systemd are stand-ins that check how they are called; Git, the server and the
sync are real. The account's Git settings rewrite GitHub addresses, as on a real server.
"""
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import uvicorn

from archivum_v2.api import create_app
from archivum_v2.memory import Memory

ROOT = Path(__file__).parents[1]
TOOLS = {
    "gh": """case "$1 $2" in
"repo create") [[ "$3 $4 $5 $7" == "alice/second-brain --private --source --push" ]] && git init -q --bare -b main "$HOME/remote.git" && git -C "$6" push -q "$HOME/remote.git" HEAD:main;;
"repo deploy-key") [[ "$3 $5 $6" == "add --repo alice/second-brain" && "$*" != *--allow-write* ]] && grep -q ^ssh-ed25519 "$4";;
*) exit 1;; esac""",
    "curl": """[[ "$*" == "-fsS https://api.github.com/meta" ]] && echo '{"ssh_keys": ["ssh-ed25519 AAAA"]}'""",
    "ssh": """[[ "$1 $2" == "-i $VAULT_SYNC/deploy_key" && "$*" == *"git@github.com git-upload-pack 'alice/second-brain.git'" ]] && exec git-upload-pack "$HOME/remote.git\"""",
    "systemctl": 'echo "$*" >> "$HOME/systemctl.log"',
}


def test_every_step_works_as_written(tmp_path):
    home, tools, app = tmp_path / "home", tmp_path / "bin", tmp_path / "app"
    for folder in (home, tools, app / ".venv" / "bin"):
        folder.mkdir(parents=True)
    for name, body in TOOLS.items():
        (tools / name).write_text(f"#!/bin/bash\n{body}\n")
        (tools / name).chmod(0o755)
    (app / ".venv" / "bin" / "python").write_text(f'#!/bin/bash\nPYTHONPATH={ROOT} exec {sys.executable} "$@"\n')
    (app / ".venv" / "bin" / "python").chmod(0o755)
    (app / "scripts").symlink_to(ROOT / "scripts")
    (home / ".gitconfig").write_text('[user]\n\tname = Alice\n\temail = alice@example.invalid\n[url "https://wrong.invalid/"]\n\tinsteadOf = git@github.com:\n')
    memory = Memory(tmp_path / "brain.sqlite")
    owner, agent = memory.issue_client("owner", "owner")["token"], memory.issue_client("laptop", "agent")["token"]
    server = uvicorn.Server(uvicorn.Config(create_app(memory, lambda text, candidates: [], worker=False, vault={"private"}), port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        pass
    url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    env = {**{name: value for name, value in os.environ.items() if not name.startswith("GIT_")}, "PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(home),
           "GITHUB_USER": "alice", "ARCHIVUM_APP": str(app), "VAULT_SYNC": str(home / "vault"), "ARCHIVUM_DB": str(memory.path), "ARCHIVUM_URL": url}
    guide = (ROOT / "docs" / "v2" / "personal-vault-setup.md").read_text()
    blocks = re.findall(r"(?ms)^```sh\n(.*?)^```", guide)

    def run(block):
        done = subprocess.run(["bash", "-euo", "pipefail", "-c", block], env=env, cwd=ROOT, capture_output=True, text=True)
        assert done.returncode == 0, f"{block}\n{done.stdout}{done.stderr}"
        return done.stdout

    try:
        for block in blocks:
            if "sync.env\"; " in block:
                note = home / "Vaults" / "second-brain" / "notes" / "kettle.md"
                note.write_text("# Kettle\n\nThe kettle is copper.")
                run('cd ~/Vaults/second-brain; git add -A; git commit -qm Kettle; git push -q "$HOME/remote.git" HEAD:main')
                assert "Synced second-brain (private:owner)" in (out := run(block)) and "updated: notes/kettle.md" in out and "1 updated" in out
                sync = block
            else:
                assert "av2_" not in run(block)  # the credential is never shown
        ask = lambda token: httpx.get(f"{url}/v1/pages?q=copper", headers={"Authorization": f"Bearer {token}"})
        assert "kettle is copper" in ask(owner).text and ask(agent).status_code == 403
        note.unlink()
        run('cd ~/Vaults/second-brain; git commit -qam Gone; git push -q "$HOME/remote.git" HEAD:main')
        assert "deleted: notes/kettle.md" in run(sync) and "copper" not in ask(owner).text
    finally:
        server.should_exit = True
        thread.join()
    assert {path.name: oct(path.stat().st_mode & 0o777) for path in (home / "vault").iterdir() if path.is_file() and path.suffix != ".pub"} == {
        "deploy_key": "0o600", "known_hosts": "0o600", "sync.env": "0o600", "sync.sh": "0o700"}
    assert (home / "systemctl.log").read_text().split("\n")[1] == "--user start archivum-v2-vault.service"


def test_the_personal_template_shares_no_plugin_and_names_its_vault():
    template = ROOT / "vault-template-personal"
    assert json.loads((template / ".archivum-vault.json").read_text())["namespace"] == "second-brain"
    assert sorted(path.name for path in (template / ".obsidian").iterdir()) == ["app.json", "templates.json"]
    assert json.loads((template / ".obsidian" / "templates.json").read_text())["folder"] == "_templates" and (template / "_templates" / "note.md").is_file()
