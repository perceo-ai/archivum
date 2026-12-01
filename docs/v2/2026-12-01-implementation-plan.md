# Archivum V2 Implementation Plan

> Execute locally in small test-first slices; the owner requested autonomous work.

**Goal:** Build the automatic, inspectable personal-memory loop described in the spec.

**Architecture:** An independent Python service uses SQLite for durable sources
and versioned facts. Client hooks call its authenticated API; an MCP adapter
and a small owner interface share the same memory operations.

**Tech Stack:** Python 3.12+, FastAPI, SQLite, MCP, pytest.

**Spec:** `docs/v2/2026-12-01-v2-spec.md`.

## Global Constraints

- Preserve v1 and existing hooks. Do not migrate v1 memory automatically.
- Never claim an unverified Instinct, live-provider or live-client integration.
- Retain provenance, two timestamps, safe supersession, retryable failures and
  authenticated access; avoid invented evidence and silent loss.

## Review Focus

- Duplicate and growing session transcripts: idempotency and appended content.
- Invalid extraction or a failed provider: durable retry without partial facts.
- Older or unrelated contradictory memories: do not retire current facts.
- Unavailable server or missing transcript: do not block work or claim capture.
- Sensitive memory: authentication, deletion and explicit LLM data exposure.

## Slices

1. Write tests for the durable SQLite memory contract, then implement source
   deduplication, atomic extraction application, recall, correction and history.
2. Test and implement the authenticated HTTP service, provider extraction,
   background retries, owner browse/edit, deletion and safe backup.
3. Test and implement the four-tool MCP adapter and Claude/Codex hooks, including
   offline retry, bounded briefs and non-destructive installation/uninstallation.
4. Add independent CI, run focused and existing regression tests, perform feasible
   live smoke tests, and clearly report all unverified external integrations.
