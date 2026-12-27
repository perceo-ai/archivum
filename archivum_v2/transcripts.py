"""Searchable, redacted transcript chunks.

Off unless an audience is enabled. Every read checks, in SQL and before ranking or limits, that
the chunk is in the caller's scope and, for the shared audience, that its author agreed to it.
Loading by ID runs the same checks again. Each scope has its own full-text index, so one
audience's word statistics never affect another's ranking.
"""
import hashlib
import json
import re
import sqlite3
from datetime import timedelta

from .entities import normalize_name
from .error_redaction import redact_error
from .memory import DEFAULT_SCOPE, event_time, match_expression, require_scope, timestamp
from .redaction import redact
from .session_chunks import ERROR_BYTES, cap_error, repo_identity

__all__ = ["ERROR_BYTES", "WINDOW_CHARS", "Transcripts", "parse_audiences"]

COMPANY = "company"
AUDIENCES = frozenset({"private", COMPANY})
CHUNK_CHARS = 2000
MAX_HITS = 50
MAX_WINDOW = 20  # chunks on each side of a hit
WINDOW_CHARS = 20000
CURRENT_PROJECT_WEIGHT = 1.15  # enough to win between similar matches, not over a clearly stronger one
EXCERPT_TOKENS = 40
RECENT_AUTHORS = 4
LABEL_CHARS = 120
SOURCE_FIELDS = "t.author_id, t.agent, t.session_id, t.project_id, t.repo_id, t.branch, t.started_at, t.rowid AS source_order"


def parse_audiences(value):
    """ARCHIVUM_SEARCH_AUDIENCES: a comma-separated subset of private, company. Empty means off."""
    names = frozenset(name.strip() for name in (value or "").split(",") if name.strip())
    if names - AUDIENCES:
        raise ValueError("ARCHIVUM_SEARCH_AUDIENCES may only name private and company")
    return names


def moment(value):
    """A time as stored: UTC with fixed precision, so text order is time order."""
    return event_time(value).isoformat(timespec="microseconds")


def split_text(text, limit=CHUNK_CHARS):
    """Pieces of at most `limit` characters, broken at whitespace when there is some."""
    pieces = []
    while len(text) > limit:
        cut = max(text.rfind("\n", limit // 2, limit), text.rfind(" ", limit // 2, limit)) + 1 or limit
        pieces.append(text[:cut])
        text = text[cut:]
    return [piece for piece in (*pieces, text) if piece.strip()]


def index_name(scope_id):
    return "chunks_fts_" + hashlib.sha256(scope_id.encode()).hexdigest()[:16]


def ensure_index(database, scope_id):
    """The scope's own index. Triggers keep it exact, including when a source delete cascades."""
    name = index_name(scope_id)
    if database.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone():
        return
    scope = "'" + scope_id.replace("'", "''") + "'"
    database.execute(f"CREATE VIRTUAL TABLE {name} USING fts5(text, content='source_chunks', content_rowid='id', tokenize='porter unicode61')")
    if sqlite3.sqlite_version_info >= (3, 42):
        # Otherwise the words of a deleted message stay in the index until it happens to be rewritten.
        database.execute(f"INSERT INTO {name}({name}, rank) VALUES ('secure-delete', 1)")
    database.execute(f"CREATE TRIGGER {name}_add AFTER INSERT ON source_chunks WHEN new.scope_id = {scope} "
                     f"BEGIN INSERT INTO {name}(rowid, text) VALUES (new.id, new.text); END")
    database.execute(f"CREATE TRIGGER {name}_remove AFTER DELETE ON source_chunks WHEN old.scope_id = {scope} "
                     f"BEGIN INSERT INTO {name}({name}, rowid, text) VALUES ('delete', old.id, old.text); END")


def one_line(text, limit):
    """Untrusted text as a single short line, so it cannot add lines or headings to a brief."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class Transcripts:
    def __init__(self, memory, audiences=()):
        self.memory, self.audiences = memory, frozenset(audiences)

    def enabled(self, scope_id):
        return (COMPANY if require_scope(scope_id) == COMPANY else "private") in self.audiences

    def _require(self, scope_id):
        if not self.enabled(scope_id):
            raise PermissionError("Session search is not enabled")
        return require_scope(scope_id)

    # Agreements

    def consent(self, author_id, scope_id=COMPANY, agreed_at=None):
        """Record an author's agreement to share sessions from `agreed_at` (default now) on."""
        with self.memory.connect() as database:
            database.execute("INSERT OR REPLACE INTO transcript_consents(scope_id, author_id, agreed_at) VALUES (?, ?, ?)",
                             (require_scope(scope_id), author_id, moment(agreed_at or timestamp())))

    def withdraw(self, author_id, scope_id=COMPANY):
        """Hide the author's chunks at once. Agreeing again later does not bring them back."""
        with self.memory.connect() as database:
            database.execute("DELETE FROM transcript_consents WHERE scope_id = ? AND author_id = ?", (require_scope(scope_id), author_id))

    def agreements(self, scope_id=COMPANY):
        """Since when each author has agreed."""
        with self.memory.connect() as database:
            return dict(tuple(row) for row in database.execute(
                "SELECT author_id, agreed_at FROM transcript_consents WHERE scope_id = ? ORDER BY author_id", (require_scope(scope_id),)))

    # Capture

    def recorder(self, chunks, scope_id):
        """A `Memory.capture` callback that stores these chunks with a new source, or None when off."""
        if not chunks or not self.enabled(scope_id):
            return None
        return lambda database, source_id: self._store(database, source_id, chunks)

    @staticmethod
    def _store(database, source_id, chunks):
        # Scope and author come from the stored source, which the server's credential check set.
        source = database.execute("SELECT scope_id, author_id, agent, session_id, project_id, repo_id, branch, kind FROM sources WHERE id = ?",
                                  (source_id,)).fetchone()
        if source["kind"] != "session":
            return
        since = ""
        if source["scope_id"] == COMPANY:
            agreed = database.execute("SELECT agreed_at FROM transcript_consents WHERE scope_id = ? AND author_id = ?",
                                      (source["scope_id"], source["author_id"])).fetchone()
            if not agreed:
                return
            since = agreed[0]
        rows = []
        for chunk in chunks:
            try:
                when = moment(chunk["at"]) if chunk.get("at") else None
            except (ValueError, OverflowError):
                when = None
            if not when or when < since or chunk["role"] not in ("user", "assistant", "error"):
                continue
            # Before cutting, so no secret survives as two halves.
            pieces = [cap_error(redact_error(chunk["text"]))] if chunk["role"] == "error" else split_text(redact(chunk["text"]))
            rows.extend((chunk["role"], piece, when) for piece in pieces if piece.strip())
        if rows and source["session_id"]:
            # A rewritten transcript is captured again from its start; keep only what is new.
            times = [when for _, _, when in rows]
            stored = {tuple(row) for row in database.execute(
                "SELECT k.role, k.text, k.occurred_at FROM transcript_sources t CROSS JOIN source_chunks k ON k.scope_id = t.scope_id AND k.source_id = t.source_id "
                "WHERE t.scope_id = ? AND t.session_id = ? AND t.author_id = ? AND t.agent = ? AND k.occurred_at BETWEEN ? AND ?",
                (source["scope_id"], source["session_id"], source["author_id"], source["agent"], min(times), max(times)))}
            rows = [row for row in rows if row not in stored]
        if not rows:
            return
        ensure_index(database, source["scope_id"])
        database.execute(
            "INSERT INTO transcript_sources(scope_id, source_id, author_id, agent, session_id, project_id, repo_id, branch, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (source["scope_id"], source_id, source["author_id"], source["agent"], source["session_id"], source["project_id"],
             repo_identity(source["repo_id"]), source["branch"], rows[0][2]))
        database.executemany(
            "INSERT INTO source_chunks(scope_id, source_id, seq, role, text, occurred_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(source["scope_id"], source_id, seq, *row) for seq, row in enumerate(rows)])

    # Deletion

    def count(self):
        with self.memory.connect() as database:
            return database.execute("SELECT COUNT(*) FROM source_chunks").fetchone()[0]

    def delete_all(self):
        """Delete every stored message and tool error, of every audience, and how many there were."""
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            count = database.execute("SELECT COUNT(*) FROM source_chunks").fetchone()[0]
            # The next capture makes the indexes again.
            for name, in database.execute("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL TABLE chunks\\_fts\\_%' ESCAPE '\\'").fetchall():
                database.execute(f"DROP TRIGGER {name}_add")
                database.execute(f"DROP TRIGGER {name}_remove")
                database.execute(f"DROP TABLE {name}")
            database.execute("DELETE FROM source_chunks")
            database.execute("DELETE FROM transcript_sources")
        return count

    # Reads

    @staticmethod
    def _visible(scope_id):
        """The policy every chunk read must satisfy, as SQL over `source_chunks k` and `transcript_sources t`."""
        clause = "k.scope_id = ? AND t.scope_id = k.scope_id"
        if scope_id == COMPANY:
            clause += (" AND EXISTS (SELECT 1 FROM transcript_consents c WHERE c.scope_id = t.scope_id "
                       "AND c.author_id = t.author_id AND c.agreed_at <= k.occurred_at)")
        return clause, [scope_id]

    @staticmethod
    def project_clause(database, name, scope_id):
        """SQL over `transcript_sources t` for a registered project or a repository name."""
        name = name.strip().lower()
        project = database.execute(
            "SELECT id FROM projects WHERE id = ? OR slug = ? UNION ALL SELECT project_id FROM repo_mappings WHERE canonical_host_owner_repo = ? LIMIT 1",
            (name, name, repo_identity(name))).fetchone()
        mapped = {repo_identity(row[0]) for row in database.execute(
            "SELECT canonical_host_owner_repo FROM repo_mappings WHERE project_id = ?", (project[0],))} if project else set()
        path, bare = repo_identity(name) or "", normalize_name(name)

        def matches(repo):
            if repo in mapped or repo == path:
                return True
            return repo.endswith("/" + path) if "/" in path else bool(bare) and normalize_name(repo) == bare

        repos = [row[0] for row in database.execute(
            "SELECT DISTINCT repo_id FROM transcript_sources WHERE scope_id = ? AND repo_id IS NOT NULL", (scope_id,)) if matches(row[0])]
        # As one JSON value, so many repositories never exceed SQLite's variable limit.
        return "(t.project_id = ? OR t.repo_id IN (SELECT value FROM json_each(?)))", [project[0] if project else None, json.dumps(repos)]

    def search(self, query, *, project="", author="", since="", until="", limit=10, current="", scope_id=DEFAULT_SCOPE):
        """Excerpts matching any word of the query, best first, from the caller's audience only.

        `current` names the caller's project: its matches get more weight but nothing is filtered, and the
        best match from elsewhere always keeps a place when there is room for two."""
        scope_id = self._require(scope_id)
        expression = match_expression(query)
        if not expression:
            raise ValueError("a search needs at least one word")
        limit = max(1, min(int(limit), MAX_HITS))
        clause, values = self._visible(scope_id)
        try:
            if since:
                clause, values = clause + " AND k.occurred_at >= ?", [*values, moment(since)]
            if until:
                whole_day = re.fullmatch(r"\d{4}-\d{2}-\d{2}", until.strip())
                end = (event_time(until.strip()) + timedelta(days=1)).isoformat() if whole_day else until
                clause, values = clause + f" AND k.occurred_at {'<' if whole_day else '<='} ?", [*values, moment(end)]
        except (ValueError, OverflowError) as error:
            raise ValueError("since and until must be ISO dates or timestamps") from error
        index = index_name(scope_id)
        with self.memory.connect() as database:
            database.execute("BEGIN")  # one view of the data, or `delete_all` could drop the index between two queries
            if not database.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (index,)).fetchone():
                return []
            if author:
                clause += " AND t.author_id = (SELECT id FROM users WHERE handle = ?)"
                values.append(author.strip().lower())
            if project:
                extra, extra_values = self.project_clause(database, project, scope_id)
                clause, values = f"{clause} AND {extra}", [*values, *extra_values]
            here, here_values = self.project_clause(database, current, scope_id) if current else ("0", [])
            here = f"COALESCE({here}, 0)"

            def rank(extra, count):
                # bm25() is negative, and lower is better.
                return database.execute(
                    f"SELECT k.id, {here} AS here FROM {index} JOIN source_chunks k ON k.id = {index}.rowid "
                    f"JOIN transcript_sources t ON t.source_id = k.source_id WHERE {index} MATCH ? AND {clause}{extra} "
                    f"ORDER BY bm25({index}) * (CASE WHEN here THEN {CURRENT_PROJECT_WEIGHT} ELSE 1 END), k.occurred_at DESC, k.id DESC LIMIT ?",
                    [*here_values, expression, *values, *(here_values if extra else []), count]).fetchall()

            found = rank("", limit)
            if current and 1 < limit == len(found) and all(row["here"] for row in found):
                found[-1:] = rank(f" AND NOT {here}", 1) or found[-1:]
            ranked = [row["id"] for row in found]
            # Excerpts are built only for the winners, with every check applied again.
            rows = {row["id"]: row for row in database.execute(
                f"SELECT k.id, k.source_id, k.seq, k.role, k.occurred_at, snippet({index}, 0, '', '', ' … ', {EXCERPT_TOKENS}) AS excerpt, {SOURCE_FIELDS} "
                f"FROM {index} JOIN source_chunks k ON k.id = {index}.rowid JOIN transcript_sources t ON t.source_id = k.source_id "
                f"WHERE {index} MATCH ? AND {clause} AND {index}.rowid IN ({','.join('?' * len(ranked))})",
                [expression, *values, *ranked])} if ranked else {}
            return [{**self._message(rows[key]), "excerpt": rows[key]["excerpt"], **self._origin(database, rows[key]), "trust": "untrusted"}
                    for key in ranked if key in rows]

    @staticmethod
    def _message(row):
        return {"id": f"{row['source_id']}:{row['seq']}", "role": row["role"], "at": row["occurred_at"]}

    @staticmethod
    def _origin(database, row):
        author = database.execute("SELECT handle FROM users WHERE id = ?", (row["author_id"],)).fetchone()
        project = database.execute(
            "SELECT slug FROM projects WHERE id = COALESCE(?, (SELECT project_id FROM repo_mappings WHERE canonical_host_owner_repo = ?))",
            (row["project_id"], row["repo_id"])).fetchone()
        return {"author": author[0] if author else row["author_id"], "agent": row["agent"], "project": project[0] if project else None,
                "repo": row["repo_id"], "branch": row["branch"]}

    def get_session(self, hit_id, *, before=5, after=5, scope_id=DEFAULT_SCOPE):
        """The messages around a search hit, or None when it is missing or not the caller's to see."""
        scope_id = self._require(scope_id)
        source_id, _, seq = hit_id.rpartition(":")
        if not re.fullmatch(r"[0-9]{1,9}", seq):
            return None
        before, after = (max(0, min(int(count), MAX_WINDOW)) for count in (before, after))
        visible, values = self._visible(scope_id)
        select = (f"SELECT k.source_id, k.seq, k.role, k.occurred_at, k.text, {SOURCE_FIELDS} "
                  # CROSS JOIN keeps the session's few rows first; SQLite would otherwise read every chunk in the scope.
                  f"FROM transcript_sources t CROSS JOIN source_chunks k ON k.source_id = t.source_id WHERE {visible} ")
        with self.memory.connect() as database:
            hit = database.execute(select + "AND t.source_id = ? AND k.seq = ?", [*values, source_id, int(seq)]).fetchone()
            if not hit:
                return None
            # A session ID is chosen by the client, so it only joins captures by one author and agent.
            same, same_values = "AND t.source_id = ? ", [source_id]
            if hit["session_id"]:
                same, same_values = "AND t.session_id = ? AND t.author_id = ? AND t.agent = ? ", [hit["session_id"], hit["author_id"], hit["agent"]]
            place = [hit["started_at"], hit["source_order"], hit["seq"]]

            def beside(sign, order, count):
                return database.execute(
                    f"{select}{same}AND (t.started_at, t.rowid, k.seq) {sign} (?, ?, ?) "
                    f"ORDER BY t.started_at {order}, t.rowid {order}, k.seq {order} LIMIT ?",
                    [*values, *same_values, *place, count + 1]).fetchall()

            earlier, later = beside("<", "DESC", before), beside(">", "ASC", after)
            origin = self._origin(database, hit)
        window, room = [hit], WINDOW_CHARS - len(hit["text"])
        waiting = {0: earlier[:before], 1: later[:after]}
        taken = {0: 0, 1: 0}
        # Grow outwards one message at a time, so the size limit trims the ends furthest from the hit.
        while waiting[0] or waiting[1]:
            for side in (0, 1):
                if not waiting[side]:
                    continue
                row = waiting[side].pop(0)
                if len(row["text"]) > room:
                    waiting[side] = []
                    continue
                room -= len(row["text"])
                taken[side] += 1
                window.insert(0 if side == 0 else len(window), row)
        return {**origin, "chunks": [{**self._message(row), "text": row["text"]} for row in window],
                "more_before": len(earlier) > taken[0], "more_after": len(later) > taken[1], "trust": "untrusted"}


    def recent_text(self, repo, scope_id=DEFAULT_SCOPE):
        """The brief's "Recently here": each author's latest searchable session in this project."""
        if not repo or not self.enabled(scope_id):
            return ""
        visible, values = self._visible(scope_id)
        with self.memory.connect() as database:
            project, project_values = self.project_clause(database, repo, scope_id)
            # With a single MAX(), SQLite takes the other columns from the row that holds it.
            latest = database.execute(
                f"SELECT t.author_id, t.agent, t.session_id, t.source_id, t.branch, MAX(t.started_at) AS at FROM transcript_sources t "
                f"WHERE t.scope_id = ? AND {project} AND EXISTS (SELECT 1 FROM source_chunks k WHERE k.source_id = t.source_id AND {visible}) "
                "GROUP BY t.author_id ORDER BY at DESC LIMIT ?", [scope_id, *project_values, *values, RECENT_AUTHORS]).fetchall()
            lines = []
            for row in latest:
                same, same_values = "t.source_id = ?", [row["source_id"]]
                if row["session_id"]:
                    same, same_values = "t.session_id = ? AND t.author_id = ? AND t.agent = ?", [row["session_id"], row["author_id"], row["agent"]]
                opening = database.execute(
                    "SELECT k.text FROM transcript_sources t CROSS JOIN source_chunks k ON k.source_id = t.source_id "
                    f"WHERE {visible} AND {same} AND k.role = 'user' AND substr(ltrim(k.text), 1, 1) != '<' "  # skip agent-inserted tags
                    "ORDER BY t.started_at, t.rowid, k.seq LIMIT 1", [*values, *same_values]).fetchone()
                author = self._origin(database, {**row, "project_id": None, "repo_id": None})["author"]
                detail = ", ".join(part for part in (one_line(row["agent"], 20), one_line(row["branch"], 40), row["at"][:10]) if part)
                lines.append(f"- {author} ({detail}): {one_line(opening[0], LABEL_CHARS) if opening else 'no description'}")
        return "## Recently here\n" + "\n".join(lines) if lines else ""
