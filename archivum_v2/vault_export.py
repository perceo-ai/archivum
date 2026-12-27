"""The company-only export: markdown for a vault's `_generated/` folder.

Built from company facts and nothing else. The scope is fixed here rather than passed in, so no
caller can export a private one. The text is the same until the facts change, so a commit shows
real changes only.
"""
from .memory import CURRENT
from .vault import GENERATED_MARKER

SCOPE = "company"
NOTICE = "Written by Archivum from company facts. Edits here are overwritten, and this folder is never imported."
SECTIONS = (("problem", "Open problems"), ("decision", "Decisions"), ("fix", "Fixes"), ("fact", "Facts"))
SECTION_FACTS = 50


def company_facts(memory):
    """Current company facts by project slug, newest first, without resolved problems."""
    with memory.connect() as database:
        rows = database.execute(
            "SELECT f.text, f.kind, f.occurred_at, f.recorded_at, u.handle, p.slug, p.label FROM facts f "
            "LEFT JOIN users u ON u.id = f.author_id LEFT JOIN projects p ON p.id = f.project_id "
            f"WHERE f.scope_id = ? AND {CURRENT} AND NOT (f.kind = 'problem' AND COALESCE(f.status, 'open') = 'resolved') "
            "ORDER BY p.slug, COALESCE(f.occurred_at, f.recorded_at) DESC, f.id", (SCOPE,)).fetchall()
    projects = {}
    for row in rows:
        projects.setdefault((row["slug"], row["label"]), []).append(row)
    return projects


def inert(text):
    """On one line, so a fact cannot add headings, and without images or HTML, which Obsidian would load from anywhere."""
    return " ".join(text.split()).replace("![", "&#33;[").replace("<", "&lt;")


def line(fact):
    date = (fact["occurred_at"] or fact["recorded_at"])[:10]
    return f"- {inert(fact['text'])} ({fact['handle'] or 'unknown'}, {date})"


def document(title, parts):
    body = "\n\n".join(f"## {heading}\n\n" + "\n".join(lines) for heading, lines in parts if lines)
    return f"{GENERATED_MARKER}\n# {title}\n\n{NOTICE}\n\n{body or 'Nothing yet.'}\n"


def export(memory):
    """Path to text for every generated file."""
    projects = company_facts(memory)
    files = {"_generated/open-problems.md": document("Open problems", [
        (label or "No project", [line(fact) for fact in facts if fact["kind"] == "problem"]) for (_, label), facts in projects.items()])}
    for (slug, label), facts in projects.items():
        parts = [(heading, [line(fact) for fact in facts if fact["kind"] == kind][:SECTION_FACTS]) for kind, heading in SECTIONS]
        files[f"_generated/summaries/{slug}.md" if slug else "_generated/company.md"] = document(label or "Company", parts)
    return files
