import argparse
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path


EVENTS = (("SessionStart", "start"), ("Stop", "stop"))
ALL_EVENTS = (*EVENTS, ("UserPromptSubmit", "prompt"))
ADAPTER = ["-m", "archivum_v2.mcp_server"]
# Prints where a program's Archivum is and a hash of its code; the names and contents count, not the place.
VERSION = """import hashlib, pathlib, archivum_v2
folder, code = pathlib.Path(archivum_v2.__file__).parent, hashlib.sha256()
for path in sorted(folder.rglob("*.py")):
    code.update(f"{path.relative_to(folder)} {hashlib.sha256(path.read_bytes()).hexdigest()} ".encode())
print(code.hexdigest(), folder)"""
CHECK = "import os, sys, archivum_v2; sys.exit(not (os.environ.get('ARCHIVUM_URL') and os.environ.get('ARCHIVUM_TOKEN')))"


# Agents start hooks in the folder they work in. Inside an Archivum checkout, or with a PYTHONPATH that names
# one, Python would load that code instead of the installed version.
RUN = "unset PYTHONPATH\nexec"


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
    for event, operation in ALL_EVENTS:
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
    path = Path(os.path.realpath(path))  # a linked settings file stays a link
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
{RUN} {shlex.quote(python)} -P "$@"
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
{RUN} {shlex.quote(python)} -P "$@"
""", 0o700)
    if not knows_settings(str(launcher)):
        raise ValueError(f"{saved} does not give both ARCHIVUM_URL and ARCHIVUM_TOKEN. Correct it, then run this again. The hooks were not changed.")
    return str(launcher)


def restore_hooks(path, before, agent):
    """Put back only our own entries, in a settings file that someone else has changed since."""
    settings, previous = read_settings(path), json.loads(before).get("hooks", {}) if before else {}
    hooks = settings.setdefault("hooks", {})
    for event, operation in ALL_EVENTS:
        suffix, groups = f" -m archivum_v2.hooks {operation} {agent}", hooks.get(event, [])
        places = [index for index, group in enumerate(groups) if is_ours(group, suffix)]
        place = places[0] if places else len(groups)
        ours = [group for group in previous.get(event, []) if is_ours(group, suffix)]
        groups = groups[:place] + ours + [group for group in groups[place:] if not is_ours(group, suffix)]
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks")
    write_private(path, json.dumps(settings, indent=2) + "\n", 0o600)


@contextmanager
def undone_on_failure(settings, agent, *others):
    """Put these files back as they were if anything goes wrong inside, or if the installer is told to stop.

    Yields a list for the settings text as the installer wrote it, to tell whether the agent changed it since."""
    before = {path: (path.read_text(), path.stat().st_mode & 0o777) if path.exists() else None for path in (settings, *others)}
    written, handlers = [], {}

    def stop(number, _frame):
        raise SystemExit(128 + number)

    for number in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) != signal.SIG_IGN:  # as under nohup
            handlers[number] = signal.signal(number, stop)
    try:
        yield written
    except BaseException:
        for number in (*handlers, signal.SIGINT):  # finish putting things back
            handlers.setdefault(number, signal.getsignal(number))
            signal.signal(number, signal.SIG_IGN)
        lost = []
        for path, kept in before.items():
            try:
                now = path.read_text() if path.exists() else None
                if now == (kept[0] if kept else None):
                    continue
                if path == settings and written and now is not None and now != written[0]:
                    restore_hooks(path, kept and kept[0], agent)
                elif kept:
                    write_private(path, *kept)
                else:
                    os.unlink(os.path.realpath(path))
            except (OSError, ValueError):
                lost.append(str(path))
        if lost:
            print(f"Could not put back: {', '.join(lost)}", file=sys.stderr)
        raise
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)


def code_hash(folder):
    """What VERSION prints for the code in this folder."""
    code = hashlib.sha256()
    for path in sorted(folder.rglob("*.py")):
        code.update(f"{path.relative_to(folder)} {hashlib.sha256(path.read_bytes()).hexdigest()} ".encode())
    return code.hexdigest()


def reason(stderr, fallback):
    """The error a Python program ended with. Anything else it printed could hold a token, so it is not repeated."""
    last = stderr.strip().splitlines()[-1:] or [""]
    found = re.match(r"(?:ModuleNotFoundError|ImportError): .*|(?:Archivum unavailable: )?[\w.]*(?:Error|Exception|Timeout)\b", last[0])
    return found.group() if found else fallback


def filled_in(value):
    """A Claude setting with its ${NAME} and ${NAME:-default} filled in. KeyError if one is not set here."""
    return re.sub(r"\$\{(\w+)(?::-([^}]*))?\}", lambda found: os.environ.get(found[1]) or (os.environ[found[1]] if found[2] is None else found[2]), value)


def registered_adapter(agent):
    """The command and environment this agent starts the MCP adapter with; None if it has none, and False if
    it starts it in a way that cannot be repeated here."""
    try:
        if agent == "claude":
            path = Path.home() / ".claude.json"
            servers = json.loads(path.read_text()).get("mcpServers", {}) if path.exists() else {}
        else:
            path = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "config.toml"
            servers = tomllib.loads(path.read_text()).get("mcp_servers", {}) if path.exists() else {}
        for server in servers.values():
            if server.get("args") == ADAPTER:
                fill = filled_in if agent == "claude" else str
                try:
                    return fill(server["command"]), {key: fill(value) for key, value in dict(server.get("env") or {}).items()}
                except KeyError:
                    return False
            if ADAPTER[1] in " ".join(map(str, server.get("args") or [])):
                return False
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise ValueError(f"the MCP adapter's entry in {path} cannot be read") from error
    return None


def check_adapter(command, environment, folder):
    """Start the MCP adapter and ask it for a brief, which only reads."""
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def ask(errors):
        with anyio.fail_after(30):
            server = StdioServerParameters(command=command, args=ADAPTER, env=environment, cwd=folder)
            async with stdio_client(server, errlog=errors) as streams, ClientSession(*streams) as session:
                await session.initialize()
                return await session.call_tool("brief", {})

    with tempfile.TemporaryFile("w+") as errors:
        try:
            answer = anyio.run(ask, errors)
        except Exception as error:
            errors.seek(0)
            raise ValueError(f"the MCP adapter does not start ({reason(errors.read(), 'no answer')})") from error
    if answer.isError:
        raise ValueError("the MCP adapter loads but gets no answer from the server; check the address, the token and the network")


def check(path, agent, program):
    """Run every installed hook and the MCP adapter as the agent will, but send and record nothing.

    They run in an empty folder, because inside an Archivum checkout Python would load that checkout
    and hide a broken installation, and with an empty spool and transcript. Returns what was checked."""
    with tempfile.TemporaryDirectory(prefix="archivum-check-") as folder:
        spool, transcript = str(Path(folder) / "spool.sqlite"), Path(folder) / "transcript.jsonl"
        transcript.touch()
        environment = {key: value for key, value in os.environ.items() if not key.startswith("ARCHIVUM_") and key != "PYTHONPATH"}
        environment["ARCHIVUM_SPOOL"] = spool

        def run(command, extra={}, **options):
            try:
                return subprocess.run(command, cwd=folder, env={**environment, **extra}, capture_output=True, text=True, timeout=30, **options)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise ValueError(f"an installed program does not run ({type(error).__name__})") from error

        # Settings that replace the spool would have the hooks upload what really waits there.
        seen = run([program, "-c", "import os; print(os.environ['ARCHIVUM_SPOOL'])"], input="").stdout.strip()
        private = seen != "{}"  # what the launcher of a machine without private memory answers
        if private and seen != spool:
            raise ValueError("the program the hooks use does not run, or its settings name an ARCHIVUM_SPOOL, which the check must not touch")
        event = json.dumps({"session_id": "archivum-install-check", "transcript_path": str(transcript), "cwd": folder, "source": "startup"})
        hooks = read_settings(path)["hooks"]
        for name, operation in ALL_EVENTS:
            for group in hooks.get(name, []):
                if is_ours(group, f" -m archivum_v2.hooks {operation} {agent}"):
                    ran = run(group["hooks"][0]["command"], shell=True, input=event)
                    if ran.returncode or "Archivum unavailable" in ran.stderr:
                        raise ValueError(f"the {name} hook fails ({reason(ran.stderr, f'exit code {ran.returncode}')})")

        def version(command, extra):
            """The hash of the code this program runs, and its folder."""
            ran = run([command, "-c", VERSION], extra, input="")
            found = ran.stdout.strip().partition(" ")
            if ran.returncode or not found[2]:
                raise ValueError(f"an installed program does not load Archivum ({reason(ran.stderr, f'exit code {ran.returncode}')})")
            return found[0], found[2]

        # Without private memory the launcher runs Python only for a session with its own address and token.
        session = {} if private else {"ARCHIVUM_URL": "http://127.0.0.1:9", "ARCHIVUM_TOKEN": "check"}
        loads = run([program, "-c", "import archivum_v2.hooks, archivum_v2.company_hook, archivum_v2.session_chunks"], session, input="")
        if loads.returncode:
            raise ValueError(f"the hooks do not load ({reason(loads.stderr, f'exit code {loads.returncode}')})")
        adapter = registered_adapter(agent) if private else False
        if adapter is not False:
            command, extra = adapter or (program, {})
            check_adapter(command, {**environment, **extra}, folder)
        # Last, because a program that still runs the previous version passes everything above.
        own, (installed, place) = code_hash(Path(__file__).parent), version(program, session)
        if installed != own:
            raise ValueError(f"the hooks run another version of Archivum than this installer, from {place}")
        if not private:
            return "Checked: the hooks load, in this version. There is no private memory here, so no server was asked."
        if adapter is False:
            return ("Checked from an unrelated folder: the hooks load, in this version, and their address and token reach the server. "
                    "The agent starts the MCP adapter in its own way, so the adapter was not checked. Nothing was sent.")
        running, place = version(command, extra)
        other = "" if running == own else f" The agent's MCP adapter runs another version, from {place}."
        return ("Checked from an unrelated folder: the hooks and the MCP adapter load, and their address and token reach the server. "
                f"The hooks run this version. Nothing was sent.{other}")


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
    folder = Path.home() / ".local" / "share" / "archivum-v2"
    standard = folder / "bin" / f"python-{args.agent}"
    checked = ""
    try:
        if args.action == "uninstall":
            configure(path, args.agent, sys.executable, False)
        else:
            present = own_launcher(path, args.agent)
            with undone_on_failure(path, args.agent, standard, folder / f"{args.agent}.env") as written:
                program = present if present and present != str(standard) and knows_settings(present) else prepare_launcher(folder, args.agent, sys.executable, args.company)
                configure(path, args.agent, program, True, company=args.company)
                written.append(path.read_text())
                try:
                    checked = check(path, args.agent, program)
                except ValueError as error:
                    raise ValueError(f"The new version was not kept: {error}. The previous hooks and launcher are restored.") from error
    except ValueError as error:
        raise SystemExit(str(error)) from error
    except OSError as error:
        raise SystemExit(f"{error.filename or path} cannot be written ({type(error).__name__}). Nothing was installed.") from error
    if checked:
        print(checked)
    print(f"Updated {path}. " + ("Review and trust the hooks in Codex /hooks." if args.agent == "codex" and args.action == "install" else ""))


if __name__ == "__main__":
    main()
