import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from archivum_v2.install import configure

ROOT = Path(__file__).parent.parent


def test_install_and_uninstall_preserve_existing_hooks(tmp_path):
    path = tmp_path / "hooks.json"
    original = {"other": True, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other-hook"}]}]}}
    path.write_text(json.dumps(original))
    configure(path, "codex", "/some/python", install=True)
    configure(path, "codex", "/some/python", install=True)
    installed = json.loads(path.read_text())
    assert len(installed["hooks"]["Stop"]) == 2
    assert len(installed["hooks"]["SessionStart"]) == 1
    configure(path, "codex", "/some/python", install=False)
    assert json.loads(path.read_text()) == original


def test_the_prompt_hook_is_installed_only_for_company_sharing(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "other-hook"}]}]}}))
    original = path.read_text()
    prompts = lambda: [group["hooks"][0]["command"] for group in json.loads(path.read_text())["hooks"]["UserPromptSubmit"]]
    configure(path, "claude", "/python", install=True)
    assert prompts() == ["other-hook"]
    configure(path, "claude", "/python", install=True, company=True)
    configure(path, "claude", "/python", install=True, company=True)
    assert prompts() == ["other-hook", "/python -m archivum_v2.hooks prompt claude"]
    configure(path, "claude", "/python", install=True)
    assert prompts() == ["other-hook"]
    configure(path, "claude", "/python", install=True, company=True)
    configure(path, "claude", "/python", install=False)
    assert json.loads(path.read_text()) == json.loads(original)


def test_invalid_settings_are_never_overwritten(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("not json")
    with pytest.raises(ValueError):
        configure(path, "claude", "/python", install=True)
    assert path.read_text() == "not json"


def test_reinstall_replaces_hooks_from_old_python_path(tmp_path):
    path = tmp_path / "settings.json"
    configure(path, "claude", "/repo/v2/.venv/bin/python", install=True)
    configure(path, "claude", "/repo/.venv/bin/python", install=True)
    installed = json.loads(path.read_text())
    for event in ("SessionStart", "Stop"):
        assert len(installed["hooks"][event]) == 1
        assert installed["hooks"][event][0]["hooks"][0]["command"].startswith("/repo/.venv/bin/python ")
    configure(path, "claude", "/elsewhere/python", install=False)
    assert "hooks" not in json.loads(path.read_text())


# The hooks must always know the server address and token, however and whenever the installer runs.

SHOW = "import os; print(os.environ.get('ARCHIVUM_URL'), os.environ.get('ARCHIVUM_TOKEN'))"


class Machine:
    def __init__(self, home, server):
        self.server, self.url = server, f"http://127.0.0.1:{server.server_port}"
        self.home, self.data = home, home / ".local" / "share" / "archivum-v2"
        self.settings = {"claude": home / ".claude" / "settings.json", "codex": home / ".codex" / "hooks.json"}

    def env(self, **values):
        kept = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_") and key != "CODEX_HOME"}
        return {**kept, "HOME": str(self.home), "PYTHONPATH": str(ROOT), **values}

    def install(self, agent="claude", action="install", *options, **values):
        return subprocess.run([sys.executable, "-m", "archivum_v2.install", action, agent, *options], env=self.env(**values), capture_output=True, text=True)

    def commands(self, agent="claude"):
        hooks = json.loads(self.settings[agent].read_text())["hooks"]
        return [handler["command"] for event in ("SessionStart", "Stop") for group in hooks[event] for handler in group["hooks"] if "archivum" in handler["command"]]

    def seen_by_hook(self, agent="claude", **values):
        """What a hook finds in its environment when the agent itself passes on nothing about Archivum."""
        found = set()
        for command in self.commands(agent):
            launcher = command.split(" -m archivum_v2.hooks ")[0]
            found.add(subprocess.run(f"{launcher} -c {shlex.quote(SHOW)}", shell=True, env=self.env(**values), capture_output=True, text=True).stdout.strip())
        assert len(found) == 1
        return found.pop()


class Archivum(BaseHTTPRequestHandler):
    """Stands in for the server: answers the brief for any token but "refused", and notes every request."""

    def answer(self):
        self.server.requests.append(f"{self.command} {self.path.split('?')[0]}")
        known = self.headers["Authorization"] != "Bearer refused"
        body = json.dumps({"text": "a brief"} if known else {"detail": "Unauthorized"}).encode()
        self.send_response(200 if known else 401)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = answer

    def log_message(self, *args):
        pass


@pytest.fixture
def machine(tmp_path):
    home = tmp_path / "a home"
    home.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Archivum) as server:
        server.requests = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield Machine(home, server)
        server.shutdown()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_installed_hooks_know_the_address_and_token_without_the_agents_environment(machine, agent):
    result = machine.install(agent, ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="tok$en 'quoted'")
    assert result.returncode == 0, result.stderr
    assert machine.seen_by_hook(agent) == f"{machine.url} tok$en 'quoted'"
    assert "tok$en" not in result.stdout + result.stderr + machine.settings[agent].read_text()
    assert (machine.data / f"{agent}.env").stat().st_mode & 0o777 == 0o600


def test_installing_again_from_a_shell_without_settings_keeps_them(machine):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    before = machine.settings["claude"].read_text()
    assert machine.install().returncode == 0
    assert machine.settings["claude"].read_text() == before
    assert machine.seen_by_hook() == f"{machine.url} first"


def test_plain_python_hooks_beside_saved_settings_are_repaired(machine):
    """What happened on 2026-12-26: the settings were there, but the hooks no longer read them."""
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    configure(machine.settings["claude"], "claude", sys.executable, install=True)
    assert machine.seen_by_hook() == "None None"
    assert machine.install().returncode == 0
    assert machine.seen_by_hook() == f"{machine.url} first"


def test_without_any_settings_nothing_is_installed(machine):
    path = machine.settings["claude"]
    configure(path, "claude", "/old/python", install=True)
    before = path.read_text()
    for values in ({}, {"ARCHIVUM_URL": machine.url}, {"ARCHIVUM_TOKEN": "secret-token"}):
        result = machine.install(**values)
        assert result.returncode != 0 and "ARCHIVUM_URL and ARCHIVUM_TOKEN" in result.stderr
        assert "Traceback" not in result.stderr and "secret-token" not in result.stderr
        assert path.read_text() == before and not machine.data.exists()


def test_incomplete_saved_settings_are_refused(machine):
    machine.data.mkdir(parents=True)
    (machine.data / "claude.env").write_text(f"ARCHIVUM_URL={machine.url}\n")
    result = machine.install()
    assert result.returncode != 0 and "claude.env" in result.stderr
    assert not machine.settings["claude"].exists()


def test_the_owners_own_working_launcher_is_kept(machine):
    launcher = machine.home / "my-launcher"
    launcher.write_text(f"#!/bin/sh\nARCHIVUM_URL={machine.url} ARCHIVUM_TOKEN=mine exec {shlex.quote(sys.executable)} \"$@\"\n")
    launcher.chmod(0o700)
    path = machine.settings["claude"]
    configure(path, "claude", str(launcher), install=True)
    before = path.read_text()
    assert machine.install().returncode == 0
    assert path.read_text() == before and machine.seen_by_hook() == f"{machine.url} mine"


def test_a_session_with_its_own_complete_settings_uses_those(machine):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert machine.seen_by_hook(ARCHIVUM_URL="http://other.test", ARCHIVUM_TOKEN="other") == "http://other.test other"
    assert machine.seen_by_hook(ARCHIVUM_URL="http://other.test") == f"{machine.url} first"  # never a mix of two


def test_other_saved_settings_are_not_overwritten(machine):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="second")
    assert result.returncode == 0 and "claude.env" in result.stdout and "second" not in result.stdout
    assert machine.seen_by_hook() == f"{machine.url} first"


def test_reinstalling_keeps_the_place_and_options_of_the_hook(tmp_path):
    path = tmp_path / "hooks.json"
    configure(path, "codex", "/launcher", install=True)
    settings = json.loads(path.read_text())
    settings["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 30
    settings["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "other-hook"}]})
    path.write_text(json.dumps(settings))
    configure(path, "codex", "/new/launcher", install=True)
    stop = json.loads(path.read_text())["hooks"]["Stop"]
    assert stop[0]["hooks"][0] == {"type": "command", "command": "/new/launcher -m archivum_v2.hooks stop codex", "timeout": 30}
    assert len(stop) == 2


def test_uninstalling_needs_no_settings(machine):
    configure(machine.settings["claude"], "claude", "/old/python", install=True)
    assert machine.install(action="uninstall").returncode == 0
    assert "hooks" not in json.loads(machine.settings["claude"].read_text())


# A member of the company who has no private Archivum: only sessions that bring company settings are handled.

@pytest.mark.parametrize("set_in_shell", [False, True])
def test_company_hooks_install_without_a_private_token_and_never_save_the_company_one(machine, set_in_shell):
    shell = {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "company-token", "ARCHIVUM_SCOPE": "company"} if set_in_shell else {}
    result = machine.install("claude", "install", "--company", **shell)
    assert result.returncode == 0, result.stderr
    assert not (machine.data / "claude.env").exists()
    assert "company-token" not in result.stdout + "".join(path.read_text() for path in machine.home.rglob("*") if path.is_file())
    assert machine.seen_by_hook(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="alice") == f"{machine.url} alice"


def test_a_personal_session_on_a_company_only_machine_is_left_alone(machine):
    machine.install("claude", "install", "--company")
    transcript = machine.home / "personal.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "dear diary"}}) + "\n")
    event = json.dumps({"session_id": "s", "transcript_path": str(transcript), "cwd": str(machine.home)})
    for command in machine.commands():
        ran = subprocess.run(command, shell=True, env=machine.env(), input=event, capture_output=True, text=True)
        assert (ran.returncode, ran.stdout.strip(), ran.stderr) == (0, "{}", "")
    assert not list(machine.home.rglob("*.sqlite"))


def test_adding_company_hooks_keeps_the_saved_private_token(machine):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="private")
    assert machine.install("claude", "install", "--company").returncode == 0
    assert machine.seen_by_hook() == f"{machine.url} private"


def test_private_memory_can_be_added_to_a_company_only_machine(machine):
    machine.install("claude", "install", "--company")
    company = {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "company-token", "ARCHIVUM_SCOPE": "company"}
    assert machine.install().returncode != 0 and machine.install(**company).returncode != 0
    assert not (machine.data / "claude.env").exists()
    assert machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="private").returncode == 0
    assert machine.seen_by_hook() == f"{machine.url} private"


# After installing, the installer runs what it installed, as the agent will, and undoes it if that fails.

def files(machine):
    """Every file an install may change, with its mode."""
    return {str(path): (path.read_bytes(), path.stat().st_mode) for path in machine.home.rglob("*") if path.is_file()}


def broken_copy(folder, module):
    """Another version of the app that can run the installer, but whose `module` fails to load."""
    shutil.copytree(ROOT / "archivum_v2", folder / "archivum_v2", ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "archivum_v2" / f"{module}.py").write_text("raise ImportError('broken on purpose')\n")
    python = folder / "python"
    python.write_text(f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(folder))} exec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o700)
    return python


def register_adapter(machine, agent, command, env=None):
    if agent == "claude":
        entry = {"type": "stdio", "command": command, "args": ["-m", "archivum_v2.mcp_server"], "env": env or []}
        (machine.home / ".claude.json").write_text(json.dumps({"mcpServers": {"archivum": entry}}))
    else:
        machine.settings["codex"].parent.mkdir(exist_ok=True)
        (machine.home / ".codex" / "config.toml").write_text(
            f'[mcp_servers.archivum]\ncommand = {json.dumps(command)}\nargs = ["-m", "archivum_v2.mcp_server"]\n')


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_an_install_is_checked_against_the_server_and_sends_nothing(machine, agent):
    result = machine.install(agent, ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode == 0, result.stderr
    assert machine.server.requests == ["GET /v1/brief"] * 2  # the start hook and the MCP adapter
    assert "MCP adapter" in result.stdout and "first" not in result.stdout


def test_the_check_leaves_waiting_conversations_alone(machine):
    from archivum_v2.hooks import Spool
    spool = Spool(machine.data / "spool.sqlite")
    with sqlite3.connect(spool.path) as database:
        database.execute("INSERT INTO queue VALUES ('waiting', 'claude', 'not sent yet')")
    before = spool.path.read_bytes()
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode == 0, result.stderr
    assert spool.path.read_bytes() == before
    assert not [request for request in machine.server.requests if request.startswith("POST")]


def test_settings_that_name_their_own_spool_are_not_checked_with_it(machine):
    """The hooks would upload what waits there."""
    machine.data.mkdir(parents=True)
    (machine.data / "claude.env").write_text(f"ARCHIVUM_URL={machine.url}\nARCHIVUM_TOKEN=first\nARCHIVUM_SPOOL={shlex.quote(str(machine.home / 'own.sqlite'))}\n")
    before = files(machine)
    result = machine.install()
    assert result.returncode != 0 and "ARCHIVUM_SPOOL" in result.stderr
    assert files(machine) == before and machine.server.requests == []


@pytest.mark.parametrize("fault", ["address", "token"])
def test_a_first_install_that_cannot_reach_the_server_is_undone(machine, fault):
    path = machine.settings["claude"]
    path.parent.mkdir()
    path.write_text('{"model": "kept"}')
    before = files(machine)
    result = machine.install(ARCHIVUM_URL="http://127.0.0.1:1" if fault == "address" else machine.url, ARCHIVUM_TOKEN="refused")
    assert result.returncode != 0 and "restored" in result.stderr
    assert "Traceback" not in result.stderr and "refused" not in result.stderr
    assert files(machine) == before


@pytest.mark.parametrize("module", ["hooks", "mcp_server"])
def test_a_version_that_does_not_load_gives_way_to_the_previous_one(machine, tmp_path, module):
    """What happened on 2026-12-27: the new version loaded only inside a checkout, so every hook failed."""
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    before = files(machine)
    python = broken_copy(tmp_path / "next", module)
    ran = subprocess.run([sys.executable, "-c", f"import sys; sys.executable = {str(python)!r}; sys.argv = ['install', 'install', 'claude']; from archivum_v2.install import main; main()"],
                         cwd=ROOT, env=machine.env(), capture_output=True, text=True)
    assert ran.returncode != 0 and "ImportError" in ran.stderr and "Traceback" not in ran.stderr
    assert files(machine) == before
    assert machine.seen_by_hook() == f"{machine.url} first"


def test_the_checkout_the_installer_runs_in_does_not_hide_a_missing_package(machine, tmp_path):
    bare = tmp_path / "bare-python"
    bare.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -S \"$@\"\n")  # no installed packages, so no archivum_v2
    bare.chmod(0o700)
    ran = subprocess.run([sys.executable, "-c", f"import sys; sys.executable = {str(bare)!r}; sys.argv = ['install', 'install', 'claude']; from archivum_v2.install import main; main()"],
                         cwd=ROOT, env=machine.env(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first"), capture_output=True, text=True)
    assert ran.returncode != 0 and not machine.settings["claude"].exists()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_the_registered_adapter_command_is_the_one_checked(machine, agent):
    register_adapter(machine, agent, str(machine.home / "gone"))
    before = files(machine)
    result = machine.install(agent, ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode != 0 and "MCP adapter" in result.stderr
    assert files(machine) == before


def test_an_adapter_registered_with_its_own_settings_passes(machine):
    register_adapter(machine, "claude", sys.executable, {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "own"})
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode == 0, result.stderr


def test_a_company_only_machine_is_checked_without_a_server(machine):
    result = machine.install("claude", "install", "--company")
    assert result.returncode == 0, result.stderr
    assert machine.server.requests == []
