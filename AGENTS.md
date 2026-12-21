# Archivum Agent Instructions

Archivum is a single-owner personal-memory service for coding agents: one
Python process backed by SQLite (`archivum_v2/`), with Claude Code and Codex
hooks that capture transcripts and inject a brief, an owner console, a stdio
MCP adapter (`retain`, `recall`, `brief`, `correct`), and an optional remote
OAuth MCP endpoint at `/mcp` (`retain`, `recall`, `brief`) for hosted agents
such as Instinct, enabled by `ARCHIVUM_PUBLIC_URL`.

Work in Linear lives in the `Archivum` project. Move an issue to `In Progress`
when starting and to `In Review` when finished.

## Source of truth

- `README.md`: running the server, linking agents, MCP, ingestion, backups and
  the privacy boundaries.
- `docs/v2/2026-12-01-v2-spec.md`: what the product must do.
- `docs/v2/2026-11-30-v1-postmortem.md`: why v1 was replaced. Read it before
  proposing anything that grows the scope back toward v1 (graphs, sharing,
  review queues, many routes and tools).

The v1 codebase was deleted from the main tree and is preserved at the `v1` git
tag. Do not restore or port v1 code without the owner asking.

## Rules

- Keep it one process and SQLite. Prefer removing code to adding subsystems.
- Never commit secrets, databases, spools or backups. Tests use synthetic data.
- Do not claim live provider, client or Instinct coverage that was not run;
  report fixture tests separately from live checks.

## Verification

```sh
uv sync --locked --group dev
uv run --locked --group dev python -m pytest -c pyproject.toml tests -q
```
