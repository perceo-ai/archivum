import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path


EVENTS = (("SessionStart", "start"), ("Stop", "stop"))
CHECK = "import os, sys, archivum_v2; sys.exit(not (os.environ.get('ARCHIVUM_URL') and os.environ.get('ARCHIVUM_TOKEN')))"


def read_settings(path):
    try:
        settings = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
            raise ValueError("invalid hooks settings")
    except (json.JSONDecodeError, OSError) as error:
        raise ValueError("cannot read hook settings") from error
    return settings


def is_ours(group, suffix):
    """One of our entries, from any Python path, e.g. an old v2/.venv install."""
    return (isinstance(group, dict) and isinstance(group.get("hooks"), list) and len(group["hooks"]) == 1
            and isinstance(group["hooks"][0], dict) and isinstance(group["hooks"][0].get("command"), str)
            and group["hooks"][0]["command"].endswith(suffix))


def configure(path, agent, python, install, company=False):
    """Point our hooks at `python`: a program that runs Python, given as a path.
    `company` adds the turn-start hook that company capture needs; private capture does not use it."""
    path = Path(path)
    if agent not in ("claude", "codex"):
        raise ValueError("unsupported agent")
    settings = read_settings(path)
    hooks = settings.setdefault("hooks", {})
    for event, operation in (*EVENTS, ("UserPromptSubmit", "prompt")):
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError("invalid hook groups")
        suffix = f" -m archivum_v2.hooks {operation} {agent}"
        wanted = install and (operation != "prompt" or company)
        command = shlex.quote(python) + suffix
        ours = [group for group in groups if is_ours(group, suffix)]
        if wanted and ours:  # in its place and with its options: Codex trusts a hook by both
            ours[0]["hooks"][0]["command"] = command
        elif wanted:
            ours = [{"hooks": [{"type": "command", "command": command, "timeout": 15}]}]
            groups = [*groups, *ours]
        groups = [group for group in groups if not is_ours(group, suffix) or (wanted and group is ours[0])]
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks")
    write_private(path, json.dumps(settings, indent=2) + "\n", 0o600)


def knows_settings(program):
    """Whether this program runs Archivum with an address and token when the agent passes on neither."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_")}
    try:
        return subprocess.run([program, "-c", CHECK], env=environment, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def own_launcher(path, agent):
    """The program our present hooks run, if both run the same one."""
    programs = set()
    for event, operation in EVENTS:
        suffix = f" -m archivum_v2.hooks {operation} {agent}"
        groups = read_settings(path).get("hooks", {}).get(event, [])
        for group in groups if isinstance(groups, list) else []:
            if is_ours(group, suffix):
                programs.add(group["hooks"][0]["command"].removesuffix(suffix))
    try:
        words = shlex.split(programs.pop()) if len(programs) == 1 else []
    except ValueError:
        return None
    return words[0] if len(words) == 1 else None


def write_private(path, text, mode):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".archivum-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def prepare_launcher(folder, agent, python, company=False):
    """A program that loads this agent's saved address and token and then runs Python. Returns its path.

    Only a private token is ever saved. A `company` machine without one handles just the sessions that
    bring company settings, and leaves the others alone."""
    saved, launcher = folder / f"{agent}.env", folder / "bin" / f"python-{agent}"
    url, token = os.environ.get("ARCHIVUM_URL"), os.environ.get("ARCHIVUM_TOKEN")
    if company or os.environ.get("ARCHIVUM_SCOPE") == "company":
        url = token = None
    if company and not saved.exists():
        write_private(launcher, f"""#!/bin/sh
# Archivum: only sessions that bring their own address and token; no private memory is set up here.
if [ -z "$ARCHIVUM_URL" ] || [ -z "$ARCHIVUM_TOKEN" ]; then
  cat > /dev/null
  echo '{{}}'
  exit 0
fi
exec {shlex.quote(python)} "$@"
""", 0o700)
        return str(launcher)
    if not saved.exists():
        if not url or not token:
            raise ValueError("Set ARCHIVUM_URL and ARCHIVUM_TOKEN, then run this again. Without them the hooks would capture but never upload. Nothing was changed.")
        write_private(saved, f"ARCHIVUM_URL={shlex.quote(url)}\nARCHIVUM_TOKEN={shlex.quote(token)}\n", 0o600)
    elif url and token:
        print(f"Kept the address and token already saved in {saved}. Edit that file to change them.")
    write_private(launcher, f"""#!/bin/sh
# Archivum: run its Python with this agent's saved address and token, unless the session brings both itself.
if [ -z "$ARCHIVUM_URL" ] || [ -z "$ARCHIVUM_TOKEN" ]; then
  set -a
  . {shlex.quote(str(saved))}
  set +a
fi
exec {shlex.quote(python)} "$@"
""", 0o700)
    if not knows_settings(str(launcher)):
        raise ValueError(f"{saved} does not give both ARCHIVUM_URL and ARCHIVUM_TOKEN. Correct it, then run this again. The hooks were not changed.")
    return str(launcher)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("agent", choices=("claude", "codex"))
    parser.add_argument("--company", action="store_true", help="also install the turn-start hook company sharing needs")
    args = parser.parse_args()
    if args.agent == "claude":
        path = Path.home() / ".claude" / "settings.json"
    else:
        path = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "hooks.json"
    try:
        program = sys.executable
        if args.action == "install":
            folder = Path.home() / ".local" / "share" / "archivum-v2"
            present = own_launcher(path, args.agent)
            standard = str(folder / "bin" / f"python-{args.agent}")
            program = present if present and present != standard and knows_settings(present) else prepare_launcher(folder, args.agent, sys.executable, args.company)
        configure(path, args.agent, program, args.action == "install", company=args.company)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    print(f"Updated {path}. " + ("Review and trust the hooks in Codex /hooks." if args.agent == "codex" and args.action == "install" else ""))


if __name__ == "__main__":
    main()
