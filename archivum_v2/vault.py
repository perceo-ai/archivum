"""Vault pages: human-edited markdown from a Git repository, indexed by heading.

Git is the source of truth. A sync client holds a credential for exactly one namespace, and
the namespace belongs to exactly one scope for ever. That pair alone decides who can read a
page; nothing written in the page does. Pages are indexed as written, never sent to a model.
"""
import argparse
import hashlib
import os
import re
import sqlite3
import uuid
from pathlib import Path

from .memory import DEFAULT_USER, Memory, match_expression, require_scope, timestamp
from .page_redaction import redact_page

SYNC_PURPOSE = "vault-sync"
GENERATED_MARKER = "<!-- archivum:generated -->"
SECTION_CHARS = 2000
PAGE_CHARS = 200_000
SYNC_PAGES = 5000  # changed pages, and deleted pages, in one sync
RECALL_PAGES = 5  # pages returned beside facts by the MCP recall tools
PATH_CHARS = 400
HEADING_CHARS = 200  # of each name in a section's heading path
KINDS = {"projects": "project", "decisions": "decision", "problems": "problem", "patterns": "pattern", "people": "person"}

FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)", re.DOTALL | re.MULTILINE)
HEADING = re.compile(r"(#{1,6})[ \t]+(.*)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
PROJECT = re.compile(r"^project:[ \t]*[\"']?(?:\[\[)?(?:projects/)?([^\n\"'\[\]|#]+)", re.MULTILINE)
WIKILINK = re.compile(r"\[\[([^\[\]|#^]+)(?:[|#^][^\[\]]*)?\]\]")


def audience(scope_id):
    return "company" if require_scope(scope_id) == "company" else "private"


def parse_audiences(value):
    """ARCHIVUM_VAULT_AUDIENCES: a comma-separated subset of private, company. Empty means off."""
    names = frozenset(name.strip() for name in (value or "").split(",") if name.strip())
    if names - {"private", "company"}:
        raise ValueError("ARCHIVUM_VAULT_AUDIENCES may only name private and company")
    return names


class VaultConflict(ValueError):
    """The namespace moved on since the client read it."""


# Markdown


def split_frontmatter(text):
    text = text.replace("\r\n", "\n")
    match = FRONTMATTER.match(text)
    return (match.group(1), text[match.end():]) if match else ("", text)


def heading_level_and_name(line):
    """`## Name ##` as (2, "Name"), or None. Plain string steps: one pattern for all of it is slow on hostile spacing."""
    match = HEADING.fullmatch(line)
    if not match:
        return None
    name = match.group(2).strip(" \t")
    unclosed = name.rstrip("#")
    if not unclosed or unclosed[-1] in " \t":
        name = unclosed.rstrip(" \t")
    return (len(match.group(1)), name) if name else None


def sections(body):
    """The body split at its headings; each section's heading is its full path, `Page > Part`, with long names cut."""
    found, trail, lines, fence = [], [], [], None

    def close():
        heading, text = " > ".join(name for _, name in trail), "\n".join(lines).strip()
        if heading or text:
            found.append({"heading": heading, "text": text})

    for line in body.splitlines():
        marker = FENCE.match(line)
        if fence:
            if marker and marker.group(1).startswith(fence) and not line.strip().strip(fence[0]):
                fence = None
        elif marker:
            fence = marker.group(1)
        elif heading := heading_level_and_name(line):
            close()
            level, name = heading
            trail = [item for item in trail if item[0] < level] + [(level, name[:HEADING_CHARS])]
            lines = [line] if len(name) > HEADING_CHARS else []  # a cut name stays whole, and searchable, in the text
            continue
        lines.append(line)
    close()
    return found


def page_path(path):
    """The path if it can be a page, else ValueError. Folders starting with `_` or `.` never are."""
    parts = path.split("/") if isinstance(path, str) else []
    if (not parts or len(path) > PATH_CHARS or not path.endswith(".md") or "\\" in path or not path.isprintable()
            or any(part in ("", ".", "..") for part in parts) or parts[-1].startswith(".")
            or any(part[0] in "_." for part in parts[:-1])):
        raise ValueError("not a vault page path")
    if redact_page(path) != path:
        raise ValueError("a page's file name looks like it holds a credential")
    return path


def slug(name):
    """How a project is written in pages and filters: `My App` and `my_app` are both `my-app`."""
    return re.sub(r"[\W_]+", "-", name.lower()).strip("-")


def is_generated(text):
    return split_frontmatter(text)[1].lstrip().startswith(GENERATED_MARKER)


def parse_page(path, text):
    frontmatter, body = split_frontmatter(text)
    folders, stem = path.split("/")[:-1], path.split("/")[-1].removesuffix(".md")
    parts = sections(body)
    title = next((part["heading"] for part in parts if part["heading"]), stem).split(" > ")[0]
    if folders[:1] == ["projects"]:
        project = folders[1] if len(folders) > 1 else stem
    else:
        project = (PROJECT.search(frontmatter) or [None, None])[1]
    project = slug(project or "") or None
    return {"title": title, "kind": KINDS.get(folders[0] if folders else "", "page"), "project": project,
            "sections": parts or [{"heading": title, "text": ""}]}


# Namespaces and credentials


def index_name(scope_id):
    """One keyword index per scope, so no scope's word statistics can move another's ranking."""
    return "page_fts_" + hashlib.sha256(require_scope(scope_id).encode()).hexdigest()[:16]


def require_namespace(namespace):
    if not isinstance(namespace, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", namespace):
        raise ValueError("namespace must be lowercase letters, numbers or dash")
    return namespace


def register_namespace(memory, namespace, scope_id):
    """Bind a namespace to a scope. Repeating it is harmless; moving it to another scope is refused."""
    scope_id, namespace = require_scope(scope_id), require_namespace(namespace)
    index, quoted = index_name(scope_id), scope_id.replace("'", "''")
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        database.execute("INSERT OR IGNORE INTO vault_namespaces(namespace, scope_id) VALUES (?, ?)", (namespace, scope_id))
        if database.execute("SELECT scope_id FROM vault_namespaces WHERE namespace = ?", (namespace,)).fetchone()[0] != scope_id:
            raise ValueError("namespace belongs to another scope")
        database.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {index} USING fts5(heading, text, tokenize='porter unicode61')")
        if sqlite3.sqlite_version_info >= (3, 42):
            # Otherwise the words of a deleted page stay in the index until it happens to be rewritten.
            database.execute(f"INSERT INTO {index}({index}, rank) VALUES ('secure-delete', 1)")
        # A trigger, so a page removed by any route (such as deleting its source) also leaves the index.
        database.execute(f"CREATE TRIGGER IF NOT EXISTS {index}_delete AFTER DELETE ON page_sections WHEN old.scope_id = '{quoted}' "
                         f"BEGIN DELETE FROM {index} WHERE rowid = old.id; END")


def namespaces(memory, scope_id):
    with memory.connect() as database:
        return [row["namespace"] for row in database.execute("SELECT namespace FROM vault_namespaces WHERE scope_id = ? ORDER BY namespace", (require_scope(scope_id),))]


def issue_sync_client(memory, namespace, scope_id, user_id=DEFAULT_USER):
    """A credential that can sync this namespace and do nothing else."""
    # Issued first, because that refuses an unknown member or scope, and binding a name is for ever.
    issued = memory.issue_client(f"vault sync: {require_namespace(namespace)}", "agent", scope_id=scope_id, user_id=user_id, purpose=SYNC_PURPOSE)
    try:
        register_namespace(memory, namespace, scope_id)
    except ValueError:
        memory.revoke_client(issued["id"])
        raise
    with memory.connect() as database:  # until this row exists the client can do nothing at all
        database.execute("INSERT INTO vault_clients(client_id, namespace) VALUES (?, ?)", (issued["id"], namespace))
    return {**issued, "namespace": namespace, "scope_id": scope_id}


def sync_principal(memory, client):
    """The client with its namespace, or None unless it is a sync client whose namespace is in its scope."""
    if not client or client.get("purpose") != SYNC_PURPOSE:
        return None
    with memory.connect() as database:
        row = database.execute(
            "SELECT n.namespace FROM vault_clients v JOIN vault_namespaces n ON n.namespace = v.namespace "
            "WHERE v.client_id = ? AND n.scope_id = ?", (client["id"], client["scope_id"])).fetchone()
    return {**client, "namespace": row["namespace"]} if row else None


# Sync


def manifest(memory, principal):
    """What the server holds for this namespace: the last synced revision and a digest and revision per live page."""
    with memory.connect() as database:
        row = database.execute("SELECT namespace, scope_id, revision FROM vault_namespaces WHERE namespace = ? AND scope_id = ?",
                               (principal["namespace"], principal["scope_id"])).fetchone()
        pages = database.execute("SELECT path, digest, revision FROM pages WHERE namespace = ? AND scope_id = ? AND deleted_at IS NULL ORDER BY path",
                                 (principal["namespace"], principal["scope_id"])).fetchall()
    return {**dict(row), "pages": {page["path"]: {"digest": page["digest"], "revision": page["revision"]} for page in pages}}


def sync(memory, principal, revision, base, upserts, deletes):
    """Apply one Git revision's changes, all or nothing.

    `base` is the revision the client saw in the manifest; if another sync landed since, nothing
    changes. A rename is a delete and an upsert in the same call, so readers never see both or neither.
    """
    scope_id, namespace = principal["scope_id"], principal["namespace"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("revision is required")
    paths = [page_path(page["path"]) for page in upserts]
    if len(set(paths)) != len(paths) or set(paths) & set(deletes):
        raise ValueError("each path may appear once")
    if any(len(page["text"]) > PAGE_CHARS for page in upserts):
        raise ValueError(f"a page may have at most {PAGE_CHARS} characters")
    if any(is_generated(page["text"]) for page in upserts):
        raise ValueError("generated files are never imported")
    ready = [_prepared(page) for page in upserts]  # before the write lock, which captures also wait for
    now = timestamp()
    with memory.connect() as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute("SELECT revision FROM vault_namespaces WHERE namespace = ? AND scope_id = ?", (namespace, scope_id)).fetchone()
        if row is None:
            raise ValueError("unknown namespace")
        if row["revision"] != base:
            raise VaultConflict("the vault was synced by someone else; run the sync again")
        for path in deletes:
            _tombstone(database, scope_id, namespace, path, revision, now)
        for page in ready:
            _upsert(database, principal, page, now)
        database.execute("UPDATE vault_namespaces SET revision = ?, synced_at = ? WHERE namespace = ?", (revision, now, namespace))
    return {"revision": revision, "updated": len(paths), "deleted": len(deletes), "altered": [page["path"] for page in ready if page["altered"]]}


def _prepared(page):
    text = redact_page(page["text"])
    return {**page, **parse_page(page["path"], text), "text": text, "digest": hashlib.sha256(text.encode()).hexdigest(), "altered": text != page["text"]}


def _live_page(database, scope_id, namespace, path):
    return database.execute("SELECT id, source_id FROM pages WHERE scope_id = ? AND namespace = ? AND path = ? AND deleted_at IS NULL",
                            (scope_id, namespace, path)).fetchone()


def _tombstone(database, scope_id, namespace, path, revision, now):
    old = _live_page(database, scope_id, namespace, path)
    if not old:
        return
    database.execute("DELETE FROM page_sections WHERE page_id = ?", (old["id"],))
    database.execute("UPDATE pages SET source_id = NULL, digest = NULL, title = '', project = NULL, attribution = NULL, committed_at = NULL, "
                     "revision = ?, synced_at = ?, deleted_at = ? WHERE id = ?", (revision, now, now, old["id"]))
    database.execute("DELETE FROM sources WHERE id = ?", (old["source_id"],))


def _upsert(database, principal, page, now):
    scope_id, namespace, path = principal["scope_id"], principal["namespace"], page["path"]
    text, digest = page["text"], page["digest"]
    project = database.execute("SELECT id FROM projects WHERE slug = ?", (page["project"],)).fetchone()
    old = _live_page(database, scope_id, namespace, path)
    source_id = old["source_id"] if old else uuid.uuid4().hex
    # The author is whoever's credential synced the page. Git's author is kept only as attribution.
    database.execute(
        "INSERT INTO sources(id, scope_id, agent, external_id, text, digest, recorded_at, status, processed, author_id, client_id, project_id, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'done', ?, ?, ?, ?, 'page') ON CONFLICT(id) DO UPDATE SET text = excluded.text, digest = excluded.digest, "
        "recorded_at = excluded.recorded_at, processed = excluded.processed, author_id = excluded.author_id, client_id = excluded.client_id, project_id = excluded.project_id",
        (source_id, scope_id, f"vault:{namespace}", path, text, digest, now, len(text), principal["user_id"], principal["id"], project["id"] if project else None))
    page_id = database.execute(
        "INSERT INTO pages(scope_id, namespace, path, source_id, title, kind, project, digest, revision, attribution, committed_at, synced_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(namespace, path) DO UPDATE SET source_id = excluded.source_id, title = excluded.title, "
        "kind = excluded.kind, project = excluded.project, digest = excluded.digest, revision = excluded.revision, attribution = excluded.attribution, "
        "committed_at = excluded.committed_at, synced_at = excluded.synced_at, deleted_at = NULL RETURNING id",
        (scope_id, namespace, path, source_id, page["title"], page["kind"], page["project"], digest, page["revision"],
         page.get("attribution"), page.get("committed_at"), now)).fetchone()[0]
    database.execute("DELETE FROM page_sections WHERE page_id = ?", (page_id,))
    for seq, section in enumerate(page["sections"]):
        section_id = database.execute("INSERT INTO page_sections(scope_id, page_id, seq, heading, text) VALUES (?, ?, ?, ?, ?)",
                                      (scope_id, page_id, seq, section["heading"], section["text"])).lastrowid
        # Only a section's own heading is indexed, so a page's title does not make all of it match.
        database.execute(f"INSERT INTO {index_name(scope_id)}(rowid, heading, text) VALUES (?, ?, ?)",
                         (section_id, section["heading"].split(" > ")[-1] or page["title"], section["text"]))


# Search


def project_slug(memory, name):
    """The slug for a project's slug, ID or repository; pages may also name a project that is not registered."""
    mapping = memory.repo_mapping(name)
    project = memory.project(name.strip().lower()) or (memory.project(mapping["project_id"]) if mapping else None)
    return slug(project["slug"] if project else name)


def search(memory, query, scope_id, limit=10, project=None):
    """Sections matching any word of the query, best first, with the page and revision they came from."""
    scope_id, expression = require_scope(scope_id), match_expression(query)
    if not expression:
        return []
    index, project = index_name(scope_id), project_slug(memory, project) if project else None
    with memory.connect() as database:
        if not database.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (index,)).fetchone():
            return []
        rows = database.execute(
            f"SELECT p.namespace, p.path, p.title, p.kind, p.project, p.revision, p.attribution, p.committed_at, p.synced_at, src.author_id, "
            f"s.heading, s.text, bm25({index}, 3.0, 1.0) AS rank "
            f"FROM {index} JOIN page_sections s ON s.id = {index}.rowid AND s.scope_id = ? "
            "JOIN pages p ON p.id = s.page_id AND p.scope_id = s.scope_id AND p.deleted_at IS NULL "
            "JOIN sources src ON src.id = p.source_id AND src.scope_id = p.scope_id "
            f"WHERE {index} MATCH ? AND (? IS NULL OR p.project = ?) ORDER BY rank, p.namespace, p.path, s.seq LIMIT ?",
            (scope_id, expression, project, project, max(1, min(int(limit), 50)))).fetchall()
        live = database.execute("SELECT namespace, path, title FROM pages WHERE scope_id = ? AND deleted_at IS NULL ORDER BY path", (scope_id,)).fetchall()
    targets = {}
    for page in live:
        by_path, by_name = targets.setdefault(page["namespace"], ({}, {}))
        by_path[page["path"]] = page
        by_name.setdefault(page["path"].split("/")[-1], []).append(page)
    return [_hit(row, query, *targets[row["namespace"]]) for row in rows]


def _hit(row, query, by_path, by_name):
    hit = dict(row)
    hit["score"] = round(-hit.pop("rank"), 6)
    hit["links"] = _links(hit["text"], by_path, by_name)
    hit["text"] = _excerpt(hit["text"], query)
    return {"type": "page", **hit, "trust": "untrusted"}


def _links(text, by_path, by_name):
    """Pages this text links to, resolved like Obsidian: by path, else by a file name only one page has."""
    links = {}
    for target in WIKILINK.findall(text):
        target = target.strip().removesuffix(".md")
        named = by_name.get(f"{target}.md", [])
        if match := by_path.get(f"{target}.md") or (named[0] if len(named) == 1 else None):
            links[match["path"]] = {"path": match["path"], "title": match["title"]}
    return list(links.values())


def _excerpt(text, query):
    if len(text) <= SECTION_CHARS:
        return text
    lowered = text.lower()
    hits = [position for term in re.findall(r"\w+", query.lower()) if (position := lowered.find(term)) >= 0]
    start = max(0, min(hits, default=0) - SECTION_CHARS // 4)
    end = start + SECTION_CHARS
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m archivum_v2.vault", description="Issue a credential that can only sync one vault namespace.")
    parser.add_argument("scope", help="company, or private:<user>")
    parser.add_argument("namespace", help="the vault's name, as in its .archivum-vault.json")
    parser.add_argument("--user", default=DEFAULT_USER, help="the member the synced pages are recorded under")
    args = parser.parse_args(argv)
    path = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    if not path.is_file():
        parser.error("the database does not exist; set ARCHIVUM_DB")
    try:
        issued = issue_sync_client(Memory(path), args.namespace, args.scope, args.user)
    except ValueError as error:
        parser.error(str(error))
    print(f"Client {issued['id']} may sync {args.namespace} into {args.scope}. Its token is shown once:")
    print(issued["token"])


if __name__ == "__main__":
    main()
