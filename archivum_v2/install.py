import argparse
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path


def configure(path, agent, python, install):
    path = Path(path)
    if agent not in ("claude", "codex"):
        raise ValueError("unsupported agent")
    try:
        settings = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
            raise ValueError("invalid hooks settings")
    except (json.JSONDecodeError, OSError) as error:
        raise ValueError("cannot read hook settings") from error
    hooks = settings.setdefault("hooks", {})
    for event, operation in (("SessionStart", "start"), ("Stop", "stop")):
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError("invalid hook groups")
        command = f"{shlex.quote(python)} -m archivum_v2.hooks {operation} {agent}"
        handler = {"type": "command", "command": command, "timeout": 15}
        group = {"hooks": [handler]}
        suffix = f" -m archivum_v2.hooks {operation} {agent}"
        # Replace our entries from any Python path, e.g. an old v2/.venv install.
        groups = [item for item in groups if not (
            isinstance(item, dict) and isinstance(item.get("hooks"), list) and len(item["hooks"]) == 1
            and isinstance(item["hooks"][0], dict) and isinstance(item["hooks"][0].get("command"), str)
            and item["hooks"][0]["command"].endswith(suffix)
        )]
        if install:
            groups.append(group)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".archivum-hooks-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(settings, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("agent", choices=("claude", "codex"))
    args = parser.parse_args()
    if args.agent == "claude":
        path = Path.home() / ".claude" / "settings.json"
    else:
        path = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "hooks.json"
    configure(path, args.agent, sys.executable, args.action == "install")
    print(f"Updated {path}. " + ("Review and trust the hooks in Codex /hooks." if args.agent == "codex" and args.action == "install" else ""))


if __name__ == "__main__":
    main()
