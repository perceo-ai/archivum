"""The company-only export: markdown for a vault's `_generated/` folder.

Built from company facts and company problem records, nothing else. The scope is fixed here rather
than passed in, so no caller can export a private one. The text is the same until the facts
change, so a commit shows real changes only.
"""
from .memory import CURRENT
from .vault import GENERATED_MARKER

SCOPE = "company"
NOTICE = "Written by Archivum from company facts. Edits here are overwritten, and this folder is never imported."
SECTIONS = (("decision", "Decisions"), ("fix", "Fixes"), ("fact", "Facts"))
SECTION_FACTS = 50


def company_facts(memory):
    """Current company facts by project slug, newest first. Problems come from their records instead."""
    with memory.connect() as database:
        rows = database.execute(
            "SELECT f.text, f.kind, COALESCE(f.occurred_at, f.recorded_at) AS at, COALESCE(u.handle, f.author_id) AS author, p.slug FROM facts f "
            "LEFT JOIN users u ON u.id = f.author_id LEFT JOIN projects p ON p.id = f.project_id "
            f"WHERE f.scope_id = ? AND f.kind != 'problem' AND {CURRENT} ORDER BY at DESC, f.id", (SCOPE,)).fetchall()
        labels = {row["slug"]: row["label"] for row in database.execute("SELECT slug, label FROM projects")}
    projects = {}
    for row in rows:
        projects.setdefault(row["slug"], []).append(row)
    return projects, labels


def open_problems(records):
    """Lines for every open company problem by project slug, or None where problem records are off."""
    if not records.transcripts.enabled(SCOPE):
        return None
    projects = {}
    for problem in records.problems(limit=None, scope_id=SCOPE):
        if problem["status"] == "resolved":
            continue
        lines = projects.setdefault(problem["project"], [])
        lines.append(line(problem["text"], problem["author"], problem["recorded_at"]))
        lines += ["  " + line(f"Fix tried: {fix['text']}", fix["author"], fix["recorded_at"]) for fix in problem["fixes"]]
        lines += ["  " + line(f"Similar fix in {fix['project'] or 'another project'}, not proven here: {fix['text']}", fix["author"], fix["recorded_at"])
                  for fix in problem["similar_fixes"]]
    return projects


def inert(text):
    """On one line, so a fact cannot add headings, and without images or HTML, which Obsidian would load from anywhere."""
    return " ".join(text.split()).replace("![", "&#33;[").replace("<", "&lt;")


def line(text, author, at):
    return f"- {inert(text)} ({author}, {at[:10]})"


def document(title, parts):
    body = "\n\n".join(f"## {heading}\n\n" + "\n".join(lines) for heading, lines in parts if lines)
    return f"{GENERATED_MARKER}\n# {title}\n\n{NOTICE}\n\n{body or 'Nothing yet.'}\n"


def export(memory, records):
    """Path to text for every generated file. Without problem records there is no open-problems file."""
    facts, labels = company_facts(memory)
    problems, files = open_problems(records), {}
    in_order = sorted(facts.keys() | (problems or {}).keys(), key=lambda slug: (slug is None, slug or ""))
    if problems is not None:
        files["_generated/open-problems.md"] = document("Open problems", [(labels.get(slug, "No project"), problems.get(slug)) for slug in in_order])
    for slug in in_order:
        parts = [("Open problems", (problems or {}).get(slug))]
        for kind, heading in SECTIONS:
            parts.append((heading, [line(fact["text"], fact["author"], fact["at"]) for fact in facts.get(slug, ()) if fact["kind"] == kind][:SECTION_FACTS]))
        files[f"_generated/summaries/{slug}.md" if slug else "_generated/company.md"] = document(labels.get(slug, "Company"), parts)
    return files
