import json
import os
import shlex
import shutil
import signal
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
        self.server.tokens.append(self.headers["Authorization"])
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
        server.requests, server.tokens = [], []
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


def checkout_with_other_code(folder):
    """A folder an agent may work in, whose archivum_v2 leaves a note when it is loaded."""
    package = folder / "archivum_v2"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f"open({str(folder / 'loaded')!r}, 'w').close()\n")
    return folder


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("way", ["folder", "PYTHONPATH"])
def test_hooks_run_the_installed_version_inside_a_checkout(machine, tmp_path, agent, private, way):
    own = {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "first"}
    result = machine.install(agent, "install", *([] if private else ["--company"]), **(own if private else {}))
    assert result.returncode == 0, result.stderr
    checkout, transcript = checkout_with_other_code(tmp_path / "checkout"), tmp_path / "session.jsonl"
    transcript.touch()
    session = {} if private else own
    if way == "PYTHONPATH":
        session = {**session, "PYTHONPATH": str(checkout)}
    event = json.dumps({"session_id": "s", "transcript_path": str(transcript), "cwd": str(checkout)})
    for command in machine.commands(agent):
        ran = subprocess.run(command, shell=True, cwd=checkout if way == "folder" else tmp_path, input=event, capture_output=True, text=True,
                             env=machine.env(ARCHIVUM_SPOOL=str(tmp_path / "spool.sqlite"), **session))
        assert ran.returncode == 0, ran.stderr
        assert not (checkout / "loaded").exists()


def test_installing_again_repairs_a_launcher_that_loads_the_checkout(machine):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    launcher = machine.data / "bin" / "python-claude"
    now = launcher.read_text()
    launcher.write_text(now.replace("unset PYTHONPATH\n", "").replace(" -P ", " "))  # as earlier versions wrote it
    assert launcher.read_text() != now
    assert machine.install().returncode == 0
    assert launcher.read_text() == now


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


# Findings of the review: what the check must also notice, and what undoing must not touch.

def other_version(folder, **changes):
    """A python that runs a complete copy of the app; `changes` replaces modules in it."""
    shutil.copytree(ROOT / "archivum_v2", folder / "archivum_v2", ignore=shutil.ignore_patterns("__pycache__"))
    for module, text in changes.items():
        (folder / "archivum_v2" / f"{module}.py").write_text(text)
    python = folder / "python"
    python.write_text(f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(folder))} exec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o700)
    return python


def install_with(machine, python, *options, before="pass", **values):
    """Run this checkout's installer as if `python` were the environment it was started from."""
    code = f"import sys; sys.executable = {str(python)!r}; sys.argv = {['install', 'install', 'claude', *options]!r}; from archivum_v2 import install; {before}; install.main()"
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=machine.env(**values), capture_output=True, text=True)


def test_an_old_version_that_still_loads_is_not_taken_for_the_new_one(machine, tmp_path):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    before = files(machine)
    old = other_version(tmp_path / "old", repos=(ROOT / "archivum_v2" / "repos.py").read_text() + "\n# older\n")
    ran = install_with(machine, old)
    assert ran.returncode != 0 and "another version" in ran.stderr and str(tmp_path / "old") in ran.stderr
    assert files(machine) == before


def test_the_same_version_in_another_folder_is_accepted(machine, tmp_path):
    ran = install_with(machine, other_version(tmp_path / "same"), ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert ran.returncode == 0, ran.stderr


def test_an_own_launcher_with_an_old_version_is_refused(machine, tmp_path):
    old = other_version(tmp_path / "old", repos=(ROOT / "archivum_v2" / "repos.py").read_text() + "\n# older\n")
    launcher = machine.home / "my-launcher"
    launcher.write_text(f"#!/bin/sh\nARCHIVUM_URL={machine.url} ARCHIVUM_TOKEN=mine exec {shlex.quote(str(old))} \"$@\"\n")
    launcher.chmod(0o700)
    configure(machine.settings["claude"], "claude", str(launcher), install=True)
    before = files(machine)
    result = machine.install()
    assert result.returncode != 0 and "another version" in result.stderr
    assert files(machine) == before


SAVE = """
import json, pathlib
def failing(path, agent, program):
    settings = json.loads(path.read_text())
    settings['permissions'] = {'allow': ['saved meanwhile']}
    settings['hooks'].setdefault('Stop', []).append({'hooks': [{'type': 'command', 'command': 'added meanwhile'}]})
    path.write_text(json.dumps(settings))
    raise ValueError('it failed')
install.check = failing
"""


@pytest.mark.parametrize("installed", [False, True])
def test_undoing_keeps_what_the_agent_saved_during_the_check(machine, installed):
    path = machine.settings["claude"]
    if installed:
        configure(path, "claude", "/previous/python", install=True)
    else:
        path.parent.mkdir()
        path.write_text('{"model": "kept"}')
    ran = install_with(machine, sys.executable, before=f"exec({SAVE!r})", ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert ran.returncode != 0 and "it failed" in ran.stderr
    settings = json.loads(path.read_text())
    assert settings["permissions"] == {"allow": ["saved meanwhile"]}
    commands = [group["hooks"][0]["command"] for groups in settings["hooks"].values() for group in groups]
    ours = [command for command in commands if "archivum" in command]
    assert "added meanwhile" in commands and len(ours) == (2 if installed else 0)
    assert all(command.startswith("/previous/python ") for command in ours)
    assert not (machine.data / "claude.env").exists()


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_an_interrupted_install_is_undone(machine, name):
    path = machine.settings["claude"]
    configure(path, "claude", "/previous/python", install=True)
    before = files(machine)
    wait = "import time\ndef slow(*args):\n    print('checking', flush=True); time.sleep(30)\ninstall.check = slow"
    # A shell starts background jobs with signals ignored, and this program would inherit that.
    usual = "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); signal.signal(signal.SIGTERM, signal.SIG_DFL); signal.signal(signal.SIGHUP, signal.SIG_DFL)"
    code = f"{usual}; import sys; sys.argv = ['install', 'install', 'claude']; from archivum_v2 import install; exec({wait!r}); install.main()"
    process = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=machine.env(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first"),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stdout.readline() == "checking\n" and files(machine) != before
    process.send_signal(getattr(signal, name))
    process.communicate(timeout=10)
    assert process.returncode != 0 and files(machine) == before


def test_an_adapter_registered_another_way_is_not_claimed_as_checked(machine):
    entry = {"command": "uv", "args": ["run", "python", "-m", "archivum_v2.mcp_server"]}
    (machine.home / ".claude.json").write_text(json.dumps({"mcpServers": {"archivum": entry}}))
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode == 0, result.stderr
    assert "adapter was not checked" in result.stdout and "the MCP adapter load" not in result.stdout


def test_an_adapter_of_another_version_is_mentioned(machine, tmp_path):
    old = other_version(tmp_path / "old", repos=(ROOT / "archivum_v2" / "repos.py").read_text() + "\n# older\n")
    register_adapter(machine, "claude", str(old), {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "own"})
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    assert result.returncode == 0, result.stderr
    assert "adapter runs another version" in result.stdout


def test_a_company_only_machine_notices_a_broken_version(machine, tmp_path):
    ran = install_with(machine, other_version(tmp_path / "next", company_hook="raise ImportError('broken on purpose')\n"), "--company")
    assert ran.returncode != 0 and "ImportError" in ran.stderr
    assert not machine.settings["claude"].exists() and not files(machine)


@pytest.mark.parametrize(("token", "set_here", "checked"), [
    ("${ARCHIVUM_TOKEN}", True, True), ("${ARCHIVUM_TOKEN:-spare}", False, True), ("${ARCHIVUM_TOKEN}", False, False)])
def test_variables_in_a_claude_adapter_entry_are_filled_in(machine, token, set_here, checked):
    machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    register_adapter(machine, "claude", sys.executable, {"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": token})
    machine.server.tokens.clear()
    result = machine.install(**({"ARCHIVUM_URL": machine.url, "ARCHIVUM_TOKEN": "mine"} if set_here else {}))
    assert result.returncode == 0, result.stderr
    assert ("adapter was not checked" in result.stdout) != checked
    assert not any("$" in token for token in machine.server.tokens)
    if checked:
        assert machine.server.tokens[-1] == ("Bearer mine" if set_here else "Bearer spare")


def test_a_settings_folder_that_cannot_be_written_leaves_nothing_behind(machine):
    folder = machine.settings["claude"].parent
    folder.mkdir()
    folder.chmod(0o500)
    try:
        result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first")
    finally:
        folder.chmod(0o700)
    assert result.returncode != 0 and "Traceback" not in result.stderr and "cannot be written" in result.stderr
    assert files(machine) == {}


@pytest.mark.parametrize("works", [True, False])
def test_a_linked_settings_file_stays_a_link(machine, works):
    path, target = machine.settings["claude"], machine.home / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text('{"model": "kept"}')
    path.parent.mkdir()
    path.symlink_to(target)
    result = machine.install(ARCHIVUM_URL=machine.url, ARCHIVUM_TOKEN="first" if works else "refused")
    assert (result.returncode == 0) == works and path.is_symlink()
    assert ("hooks" in json.loads(target.read_text())) == works
