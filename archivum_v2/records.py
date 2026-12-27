"""Problems and fixes as facts with a kind, an open or resolved state, and links.

A problem stays open until someone resolves it or confirms a fix for it; extraction never changes
that. A fix belongs to its problem's project. Similar records elsewhere in the same audience are
linked as advice only. Shares the session search setting.
"""
import hashlib
import re
import uuid

from .entities import entity_key, normalize_name
from .memory import CURRENT, DEFAULT_SCOPE, DEFAULT_USER, RECORD_AGENT, keyword_key, timestamp
from .redaction import redact
from .topics import normalize_topic
from .transcripts import COMPANY, one_line

STOP_WORDS = frozenset("the and for with when then that this from into after before not are was has have its our out all but can".split())
MIN_SHARED = 3
MIN_OVERLAP = 0.5
MAX_SIMILAR = 5
MAX_ADVICE = 3
BRIEF_PROBLEMS = 3
MAX_CHARS = 10000
BRIEF_CHARS = 160


def terms(text):
    return {keyword_key(word) for word in re.findall(r"\w+", text.lower()) if len(word) > 2 and word not in STOP_WORDS}


def similarity(left, right):
    """Shared words over the smaller text's words, or 0 when too few are shared to mean anything."""
    shared = len(left & right)
    score = shared / min(len(left), len(right)) if shared >= MIN_SHARED else 0
    return score if score >= MIN_OVERLAP else 0


class Records:
    def __init__(self, memory, transcripts):
        self.memory, self.transcripts = memory, transcripts

    def _require(self, scope_id):
        if not self.transcripts.enabled(scope_id):
            raise PermissionError("Problem and fix records are not enabled")

    def _project(self, name, scope_id):
        """(registered project ID or None, entity name or None) for a project or repository name."""
        if not (name or "").strip():
            return None, None
        project = self.memory.project(name.strip().lower())
        if not project:
            mapping = self.memory.repo_mapping(name)
            project = self.memory.project(mapping["project_id"]) if mapping else None
        if not project and scope_id == COMPANY:
            raise ValueError("unknown project")
        return (project["id"], project["slug"]) if project else (None, normalize_name(name))

    @staticmethod
    def _load(database, scope_id):
        """Current records by ID, a map from every earlier version's ID to its current one, and the links."""
        rows = {row["id"]: dict(row) for row in database.execute(
            "SELECT f.id, f.text, f.kind, f.status, f.topic, f.project_id, f.author_id, f.recorded_at, p.slug, u.handle FROM facts f "
            "LEFT JOIN projects p ON p.id = f.project_id LEFT JOIN users u ON u.id = f.author_id "
            f"WHERE f.scope_id = ? AND f.kind IN ('problem', 'fix') AND {CURRENT}", (scope_id,))}
        current = {row["id"]: row["now"] for row in database.execute(
            "WITH RECURSIVE line(now, id, before) AS ("
            f"SELECT f.id, f.id, f.supersedes FROM facts f WHERE f.scope_id = ? AND f.kind IN ('problem', 'fix') AND {CURRENT} "
            "UNION ALL SELECT line.now, f.id, f.supersedes FROM line JOIN facts f ON f.id = line.before AND f.scope_id = ?) "
            "SELECT now, id FROM line", (scope_id, scope_id))}
        links = [(current[row["from_id"]], current[row["to_id"]], row["kind"]) for row in database.execute(
            "SELECT from_id, to_id, kind FROM fact_links WHERE scope_id = ? ORDER BY created_at, rowid", (scope_id,))
            if row["from_id"] in current and row["to_id"] in current]
        return rows, current, links

    @staticmethod
    def _brief(row):
        entity = entity_key(row["topic"])
        name = row["slug"] or (entity.split(":", 1)[1] if entity and ":" in entity else None)
        return {"id": row["id"], "text": row["text"], "project": name, "author": row["handle"] or row["author_id"], "recorded_at": row["recorded_at"]}

    def _insert(self, database, kind, text, scope_id, author_id, client_id, project_id, topic):
        """Store the record with its own finished source, so it is never sent to the extractor."""
        source_id, fact_id, now = uuid.uuid4().hex, uuid.uuid4().hex, timestamp()
        database.execute(
            "INSERT INTO sources(id, scope_id, agent, external_id, text, digest, recorded_at, status, author_id, client_id, project_id, kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'done', ?, ?, ?, 'manual')",
            (source_id, scope_id, RECORD_AGENT, source_id, text, hashlib.sha256(text.encode()).hexdigest(), now, author_id, client_id, project_id))
        database.execute(
            "INSERT INTO facts(id, scope_id, text, occurred_at, recorded_at, source_id, topic, author_id, project_id, kind, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fact_id, scope_id, text, now, now, source_id, topic, author_id, project_id, kind, "open" if kind == "problem" else None))
        database.execute("INSERT INTO fact_sources(scope_id, fact_id, source_id) VALUES (?, ?, ?)", (scope_id, fact_id, source_id))
        self.memory._sync_index(database)
        return fact_id

    @staticmethod
    def _link(database, scope_id, from_id, to_id, kind):
        database.execute("INSERT OR IGNORE INTO fact_links(scope_id, from_id, to_id, kind, created_at) VALUES (?, ?, ?, ?, ?)",
                         (scope_id, from_id, to_id, kind, timestamp()))

    def _link_similar(self, database, scope_id, fact_id, text, exclude=()):
        """Link the closest other records in this scope. A fix is compared with its problem's words too."""
        rows, _, links = self._load(database, scope_id)
        described = {key: row["text"] for key, row in rows.items()}
        for fix, problem, kind in links:
            if kind == "fixes":
                described[fix] += " " + rows[problem]["text"]
        own = terms(text)
        scored = [(similarity(own, terms(other)), key) for key, other in described.items() if key != fact_id and key not in exclude]
        for _, key in sorted((item for item in scored if item[0]), key=lambda item: -item[0])[:MAX_SIMILAR]:
            self._link(database, scope_id, fact_id, key, "similar")

    @staticmethod
    def _set_status(database, scope_id, problem, status, author_id, client_id, fix_id=None):
        if problem["status"] == status:
            return
        database.execute("UPDATE facts SET status = ? WHERE scope_id = ? AND id = ?", (status, scope_id, problem["id"]))
        database.execute("INSERT INTO problem_events(scope_id, problem_id, status, fix_id, author_id, client_id, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (scope_id, problem["id"], status, fix_id, author_id, client_id, timestamp()))

    @staticmethod
    def _clean(text):
        text = redact(text.strip()) if isinstance(text, str) else ""
        if not text:
            raise ValueError("text is required")
        if len(text) > MAX_CHARS:
            raise ValueError(f"text is longer than {MAX_CHARS} characters")
        return text

    def add_problem(self, text, project="", *, scope_id=DEFAULT_SCOPE, author_id=DEFAULT_USER, client_id=None):
        """Record an open problem; an identical open one in the same project is returned instead."""
        self._require(scope_id)
        text = self._clean(text)
        project_id, name = self._project(project, scope_id)
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            topic = self.memory._redirect(database, normalize_topic(f"project:{name}:problem") if name else None, scope_id)
            rows, _, _ = self._load(database, scope_id)
            for row in rows.values():
                if row["kind"] == "problem" and row["status"] == "open" and (row["project_id"], row["topic"]) == (project_id, topic) \
                        and row["text"].lower() == text.lower():
                    return {**self._brief(row), "status": "open"}
            fact_id = self._insert(database, "problem", text, scope_id, author_id, client_id, project_id, topic)
            self._link_similar(database, scope_id, fact_id, text)
            return {**self._brief(self._load(database, scope_id)[0][fact_id]), "status": "open"}

    def add_fix(self, text, problem_id=None, project="", confirmed=False, *, scope_id=DEFAULT_SCOPE, author_id=DEFAULT_USER, client_id=None):
        """Record a fix. Only `confirmed`, for a problem in the same project, resolves that problem."""
        self._require(scope_id)
        text = self._clean(text)
        project_id, name = self._project(project, scope_id)
        if confirmed and not problem_id:
            raise ValueError("a confirmed fix needs its problem_id")
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            topic = self.memory._redirect(database, normalize_topic(f"project:{name}:fix") if name else None, scope_id)
            problem = self._problem(database, scope_id, problem_id) if problem_id else None
            if problem:
                if name and (project_id, entity_key(topic)) != (problem["project_id"], entity_key(problem["topic"])):
                    raise ValueError("the problem belongs to another project")
                entity = entity_key(problem["topic"])
                project_id, topic = problem["project_id"], f"{entity}:fix" if entity else None
            fact_id = self._insert(database, "fix", text, scope_id, author_id, client_id, project_id, topic)
            if problem:
                self._link(database, scope_id, fact_id, problem["id"], "fixes")
                if confirmed:
                    self._set_status(database, scope_id, problem, "resolved", author_id, client_id, fact_id)
            self._link_similar(database, scope_id, fact_id, f"{text} {problem['text'] if problem else ''}", exclude={problem["id"]} if problem else ())
            return self._brief(self._load(database, scope_id)[0][fact_id])

    def _problem(self, database, scope_id, problem_id):
        problem = self._load(database, scope_id)[0].get(problem_id)
        if not problem or problem["kind"] != "problem":
            raise ValueError("problem is missing or already superseded")
        return problem

    def set_status(self, problem_id, status, *, scope_id=DEFAULT_SCOPE, author_id=DEFAULT_USER, client_id=None):
        self._require(scope_id)
        if status not in ("open", "resolved"):
            raise ValueError("status must be open or resolved")
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            problem = self._problem(database, scope_id, problem_id)
            self._set_status(database, scope_id, problem, status, author_id, client_id)
            return {**self._brief(problem), "status": status}

    def problems(self, project="", status="", limit=20, *, scope_id=DEFAULT_SCOPE):
        """Problems, newest first, each with its own fixes, its status history, and similar fixes as advice. `limit` None means all."""
        self._require(scope_id)
        if status not in ("", "open", "resolved"):
            raise ValueError("status must be open or resolved")
        try:
            project_id, name = self._project(project, scope_id)
        except ValueError:
            return []
        with self.memory.connect() as database:
            rows, current, links = self._load(database, scope_id)
            entity = entity_key(self.memory._redirect(database, normalize_topic(f"project:{name}:problem"), scope_id)) if name else None
            chosen = [row for row in rows.values() if row["kind"] == "problem" and (not status or row["status"] == status)
                      and (not name or (project_id and row["project_id"] == project_id) or (entity and entity_key(row["topic"]) == entity))]
            chosen.sort(key=lambda row: (row["recorded_at"], row["id"]), reverse=True)
            chosen = chosen if limit is None else chosen[:max(1, min(int(limit), 100))]
            history = {}
            for event in database.execute(
                    "SELECT e.problem_id, e.status, e.fix_id, e.at, COALESCE(u.handle, e.author_id) AS author FROM problem_events e "
                    "LEFT JOIN users u ON u.id = e.author_id WHERE e.scope_id = ? ORDER BY e.id", (scope_id,)):
                history.setdefault(current.get(event["problem_id"]), []).append({key: event[key] for key in ("status", "fix_id", "author", "at")})
        fixes, near = {}, {}
        for left, right, kind in links:
            if kind == "fixes":
                fixes.setdefault(right, []).append(left)
            else:
                near.setdefault(left, []).append(right)
                near.setdefault(right, []).append(left)
        listed = []
        for row in chosen:
            own = fixes.get(row["id"], [])
            # A similar record leads to advice either because it is a fix or through its own fixes.
            advice = [fix for other in near.get(row["id"], ()) for fix in ([other] if rows[other]["kind"] == "fix" else fixes.get(other, ()))]
            advice = [fix for fix in dict.fromkeys(advice) if fix not in own][:MAX_ADVICE]
            listed.append({**self._brief(row), "status": row["status"], "fixes": [self._brief(rows[fix]) for fix in own],
                           "similar_fixes": [self._brief(rows[fix]) for fix in advice], "history": history.get(row["id"], []), "trust": "untrusted"})
        return listed

    def open_text(self, repo, scope_id=DEFAULT_SCOPE):
        """The brief's open problems for a repository, each with one similar fix as advice."""
        if not repo or not self.transcripts.enabled(scope_id):
            return ""
        lines = []
        for problem in self.problems(repo, "open", BRIEF_PROBLEMS, scope_id=scope_id):
            line = f"- {one_line(problem['text'], BRIEF_CHARS)} (by {problem['author']}, {problem['recorded_at'][:10]})"
            for fix in problem["similar_fixes"][:1]:
                line += f"; similar fix in {fix['project'] or 'another project'}: {one_line(fix['text'], BRIEF_CHARS)}"
            lines.append(line)
        return "## Open problems\n" + "\n".join(lines) if lines else ""
