import re


def canonical_repo(value):
    """`host/owner/repo` for any way of writing a remote. Credentials and ports are dropped."""
    text = (value or "").strip().lower().rstrip("/").removesuffix(".git")
    url = re.fullmatch(r"(?:https?|ssh|git)://(?:[^/]*@)?([^/:]+)(?::\d+)?/(.+)", text)
    scp = re.fullmatch(r"(?:[^/]*@)?([^/:]+):(.+)", text)  # git@host:owner/repo
    match = url or scp
    return f"{match[1]}/{match[2].lstrip('/')}" if match else re.sub(r"^[^/]*@", "", text)
