"""Write Archivum's company summaries and open problems into a vault's `_generated/` folder.

Needs a company agent's token with the `sessions` permission, not the sync credential. Only files
under `_generated/` are written, and only files Archivum generated are removed. Nothing is
committed: read the diff, then commit it yourself. Git keeps whatever is committed for good.

A person's work is never lost: if a file this would replace or remove has changes that are not
committed, or was not written by Archivum, nothing is written and the files are named. The
checkout must be a company vault this server syncs.

Usage:
    ARCHIVUM_TOKEN=... python scripts/export_vault.py --repo ~/hexera-brain --url https://host
"""

import argparse
import os
import re
import sys
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from sync_vault import SyncError, checked, committed_files, git, read_blobs, vault_name  # noqa: E402

from archivum_v2.vault import is_generated  # noqa: E402

FOLDER = "_generated"
SAFE_PATH = re.compile(r"_generated/(?:summaries/)?[a-z0-9][a-z0-9-]*\.md")


def lines(data):
    return data.replace(b"\r\n", b"\n")


def why_not(target, blob, repo):
    """Why replacing or removing this file could lose a person's work, or None."""
    if not target.exists():
        return None
    if not target.is_file():
        return "is not a file"
    # Compared with the commit itself: `git status` can be told to ignore a file.
    present = target.read_bytes()
    if not blob or lines(read_blobs(repo, [blob])[0]) != lines(present):
        return "has changes that are not committed"
    return None if is_generated(present.decode("utf-8", errors="replace")) else "was not written by Archivum"


def replace(target, text):
    """Write beside the file and swap it in, so another hard link to the old file keeps its text."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh = target.with_name(f".{target.name}.{uuid.uuid4().hex}.new")  # its own name, so one left by a killed export is not in the way
    try:
        with open(fresh, "x", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(fresh, target)
    finally:
        fresh.unlink(missing_ok=True)


def export(repo, client):
    repo = Path(repo)
    tracked = committed_files(repo, git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip())
    namespace = vault_name(repo, tracked)
    answer = checked(client.get("/v1/vault/export"))
    if namespace not in answer["namespaces"]:
        raise SyncError(f"this checkout is {namespace}, which is not a company vault on this server")
    files = answer["files"]
    if not all(SAFE_PATH.fullmatch(path) and is_generated(text) for path, text in files.items()):
        raise SyncError("the server sent something that is not a generated file")
    present = [path for path in (repo / FOLDER, repo / FOLDER / "summaries", *(repo / FOLDER).rglob("*")) if path.is_symlink()]
    if present:
        raise SyncError(f"{present[0].relative_to(repo)} is a link; remove it first")
    written = [path for path, text in sorted(files.items())
               if not ((repo / path).is_file() and lines((repo / path).read_bytes()) == text.encode())]
    removed = [path for path in sorted(target.relative_to(repo).as_posix() for target in (repo / FOLDER).rglob("*.md") if target.is_file())
               if path not in files and is_generated((repo / path).read_text(encoding="utf-8", errors="replace"))]
    unsafe = [f"{path} {reason}" for path in written + removed if (reason := why_not(repo / path, tracked.get(path), repo))]
    if unsafe:
        raise SyncError("nothing was written, because work could be lost. Commit, move or discard these first:\n  " + "\n  ".join(unsafe))
    for path in written:
        replace(repo / path, files[path])
    for path in removed:
        (repo / path).unlink()
    return {"written": written, "removed": removed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=".", help="the vault's Git checkout")
    parser.add_argument("--url", default=os.environ.get("ARCHIVUM_URL", ""))
    args = parser.parse_args(argv)
    token = os.environ.get("ARCHIVUM_TOKEN")
    if not args.url or not token:
        parser.error("--url (or ARCHIVUM_URL) and ARCHIVUM_TOKEN are required")
    try:
        with httpx.Client(base_url=args.url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=60) as client:
            result = export(Path(args.repo).expanduser(), client)
    except (SyncError, httpx.HTTPError, OSError) as error:
        print(f"Vault not exported: {error}", file=sys.stderr)
        return 1
    for change, paths in result.items():
        for path in paths:
            print(f"{change}: {path}")
    print("Review the changes under _generated/ before committing them." if any(result.values()) else "Nothing changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
