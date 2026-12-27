"""Write Archivum's company summaries and open problems into a vault's `_generated/` folder.

Needs an ordinary company reader's token, not the sync credential. Only files under
`_generated/` are written, and only files Archivum generated are removed. Nothing is
committed: read the diff, then commit it yourself. Git keeps whatever is committed for good.

Usage:
    ARCHIVUM_TOKEN=... python scripts/export_vault.py --repo ~/hexera-brain --url https://host
"""

import argparse
import os
import re
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from sync_vault import SyncError, checked  # noqa: E402

from archivum_v2.vault import is_generated  # noqa: E402

FOLDER = "_generated"
SAFE_PATH = re.compile(r"_generated/(?:summaries/)?[a-z0-9][a-z0-9-]*\.md")


def export(repo, client):
    repo = Path(repo)
    files = checked(client.get("/v1/vault/export"))["files"]
    if not all(SAFE_PATH.fullmatch(path) and is_generated(text) for path, text in files.items()):
        raise SyncError("the server sent something that is not a generated file")
    present = [path for path in (repo / FOLDER, repo / FOLDER / "summaries", *(repo / FOLDER).rglob("*")) if path.is_symlink()]
    if present:
        raise SyncError(f"{present[0].relative_to(repo)} is a link; remove it first")
    written, removed = [], []
    for path, text in sorted(files.items()):
        target = repo / path
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(path)
    for target in sorted((repo / FOLDER).rglob("*.md")):
        path = target.relative_to(repo).as_posix()
        if path not in files and is_generated(target.read_text(encoding="utf-8", errors="replace")):
            target.unlink()
            removed.append(path)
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
