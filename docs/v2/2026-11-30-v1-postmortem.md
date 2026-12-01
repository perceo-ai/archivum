# Archivum v1 post-mortem

Date: 2026-11-30. v1 frozen as git tag `v1` (`a22ca12`).

Scope: how a user and their agents actually interact with Archivum, from install
to what gets written to what gets read. Evidence is file:line against the `v1`
tag (backend paths relative to `apps/backend/archivum/`). Items marked
*[inference]* were read from code, not observed running.

## One-paragraph verdict

v1 is a memory system whose memory loop depends on the model volunteering to
use it, and it didn't. Reads only happen if the agent decides to call one of
29 tools; nothing injects context. Writes that matter only happen if the agent
calls `record_work`; automatic capture stores transcripts but never turns them
into recallable knowledge. What does get stored is mostly a code graph (millions
of rows) plus agent-authored notes whose confidence the server fabricates.
Meanwhile the operational surface — 13 moving parts to set up, a server that
OOM-looped for weeks — consumed the effort that should have gone into the loop.

## 1. Install and onboarding

- **~13 moving parts** before the first useful read: Docker + Node + git on a
  server, 6 containers, `.env`, a tunnel with two hostnames, two public-URL
  env vars, owner auth, a provisioning token, CLI on PATH, per-client MCP
  config, the skill, a CLAUDE.md block, a Stop hook (needs `jq`), then
  `archivum index` in every repo.
- **Success is reported without being checked.** `install` ignores the Compose
  exit code (`packages/archivum-cli/src/install.js:38-39`); `connect` prints
  "Linked" before verifying and exits 0 when verification fails
  (`connect.js:462,499-508`). The installer never asks for `MCP_PUBLIC_URL`, so
  the first link from another machine 503s (`api/devices.py:213-218`).
- **Instructions arrive ~4 times** (global CLAUDE.md, skill, repo CLAUDE.md,
  AGENTS.md) and **contradict the code**: they say `repo="archivum"`, the
  indexer names this checkout `perceo-ai-archivum` from its remote
  (`index-repo.js:73-95`). The global block is written once and never updated
  (`habits.js:189-195`), so stale guidance is permanent.
- **Uninstall/revoke leaves the hooks.** After revoke, the Stop hook keeps
  blocking sessions demanding `record_work` (`habits.js:111-180`).
- **Agents are told to do things they can't.** `index_repository` resolves
  paths on the server and runs past the tunnel's 100s limit
  (`mcp/server.py:703-712`), yet README and UX docs still offer it.
- **The server was unhealthy in production**: 21–31 GB vault, 79 restarts,
  11 repos stuck `indexing`, capture silently off (commit `88fa9a0`); Kuzu at
  11.4 GB (`ed88f4a`); OOM every 61 min (`5f6f708`). It is 502 today.

## 2. When memory is read

- **Reads are 100% model-initiated.** No SessionStart or UserPromptSubmit hook;
  the only hook is Stop, and it only asks for writes (`habits.js:236-240`).
  The project measured that agents with the tools available wrote nothing
  ("four subagents, real work, zero writes", `habits.js:8-10`); reads have even
  less prompting *[inference]*.
- **29 MCP tools, 7+ overlapping retrieval entry points** (`search_wiki`,
  `retrieve_memory`, `query`, `build_context_package`, `retrieve_code_context`,
  `recall_fix`, `load_agent_memory`, plus `dispatch_command`). The skill names 7
  tools total and never mentions the hybrid retriever (`retrieve_memory`).
- **The skill documents a parameter the tool doesn't have.** SKILL.md:70 says
  pass `include_source=true`; the retriever supports it
  (`retrieval/context.py:54`) but `retrieve_code_context` never exposes it
  (`mcp/server.py:746-771`). Agents can't get code bodies.
- **Code retrieval is lexical-only**: trigram seeds, top 3, BFS
  (`archgraph/retrieval.py:10,47-57`). Paraphrased questions miss.
- **Unmatched general queries return the owner's profile** (`person:self` seed
  fallback, `retrieval/context.py:100-105`) instead of "nothing".
- **Each read scans up to 10k objects in Python** (`fixes.py:529`,
  `context.py:68`); cost grows with the vault.
- **`recall_fix` over-matches**: overlap ÷ *smaller* token set ≥ 0.5
  (`fixes.py:288,312-322`) — a two-word symptom matches anything sharing a word.
- **Channels fail silently**: each hybrid channel swallows errors
  (`retrieval/hybrid.py:129-164`); a dead index looks like "no evidence".
- **Prerequisite chain** before a code read: `list_repositories` → shell
  `archivum index` → exact repo name → `retrieve_code_context`; a wrong name
  returns the generic "no cited knowledge" rather than "not indexed".

## 3. What gets written

- **Automatic capture never produces recallable knowledge.** The Stop hook
  uploads transcripts to `/api/sources/capture`, which only queues regex
  distillation (`api/capture.py:96-109`). Session/fix records come only from
  `record_work` or the transcript watcher, which is off by default
  (`capture/transcript_watch.py`). So `recall_fix` sees only what agents chose
  to record.
- **`record_work` fabricates evidence.** Given `verified_by`, it synthesizes a
  failing Bash call before the edits and a passing one after
  (`mcp/server.py:837-842`) — exactly the pattern the verifier rewards with
  confidence 0.9 (`fixes.py:214-231,366`).
- **Everything becomes a `fix`.** Decisions and gotchas are stored as
  `kind="fix"` with the sentence as "symptom"; without `changed_paths` they're
  stored but unrecallable (`mcp/server.py:871-884`). Production: 204 fixes of
  235 sessions.
- **Transcript re-uploads pile up.** Each Stop uploads the longer transcript as
  a new Source version with its own distillation run *[inference]*
  (`capture/store.py:65-67`, `memory/service.py:522`).
- **"Atoms" are keyword hits, not facts.** Any sentence with "don't"/"must" is a
  `constraint`, "I want" a `preference` (`memory/atoms.py:79-97`). LLM evaluator
  off by default. Persona is built from these.
- **No consolidation, supersession, or forgetting.** Merge only for near-exact
  fix keys/atom text; contradictions are a negation regex that flags for review
  (`memory/conflicts.py:28-60`); nothing accepted is ever retired. Pages are
  overwritten whole, last writer wins.
- **The person is one node named "Me"** (`knowledge/personal_root.py:9-40`). No
  entities, projects, or people are extracted from captured work.
- **Storage is dominated by code, not memory**: cleanup removed 17.2M orphaned
  rows against 204 fixes, 235 sessions, 51 pages (`88fa9a0`).

## 4. Root causes

1. **The loop was opt-in for the model.** Both reading and writing relied on
   instructions persuading the agent. Instructions were duplicated, stale, and
   wrong in places; the one hook targeted writes and nagged.
2. **The system tried to be four products**: personal wiki, code-intelligence
   graph (Archgraph), bug memory, and governed memory assets (Tencent parity).
   Each added tools, tables, and background jobs; none got a tight loop.
3. **Write quality was never the unit of work.** No LLM extraction of durable
   facts; regex atoms; fabricated confidence; everything a `fix`; no update or
   supersession. The "second brain" is append-only transcripts plus a graph.
4. **Operational weight outran a single-user product.** Self-hosted multi-service
   stack (SQLite + Qdrant + Kuzu + workers + tunnel) for one person, failing
   silently and repeatedly.
5. **Verification gaps.** Hooks matched hand-written fixtures but not reality
   (`#62`); progress.md marked things "Verified" that were never run live.

## 5. What worked and is worth keeping

- Honest empty results in `recall_fix` / `retrieve_memory` (`insufficient_evidence`).
- Immutable source store + provenance/citations on everything.
- Hybrid RRF retrieval design (`retrieval/hybrid.py`) — sound, just unused.
- `recallable: false` feedback in `record_work` telling the agent the truth.
- Device-key linking concept (one token, one command) — the idea is right, the
  execution reported false success.

## 6. Decision: v2 is a personal second brain

The owner wants agents to already know what is happening in their life and what
they have learned, not another repository intelligence product. The primary
sources are coding-agent sessions and Instinct; the primary readers are agents,
while the owner needs to browse and correct the result. Capture and session-start
reading must happen without relying on the model to remember a tool call.

Retire the code graph, wiki, review-queue and multi-service architecture from the
v2 critical path. Keep provenance, honest failure reporting and the ability to
correct memory. Preserve v1 at the local `v1` tag; v2 starts separately and does
not silently migrate potentially low-quality v1 facts.

## 7. External integration reality

Instinct is the personal assistant at [instinct.com](https://instinct.com/), not
the unrelated veterinary or security products. Its public site describes a
text/phone assistant that uses a phone and computer; its [privacy
policy](https://instinct.com/privacy-policy) describes connected services. As
checked on 2026-12-01, neither establishes a public API, custom MCP client, or
transcript export. [An independent integration guide](https://docs.simplified.com/setup/instinct)
likewise treats a custom MCP connection as unverified. Do not claim a working
two-way integration, send it credentials in chat, or assume that an email delivery
path is a two-way memory sync. The v2 server exposes authenticated interfaces
that could support an integration once Instinct's actual capabilities are proven.

## 8. Lessons from related systems

- [mem0](https://github.com/mem0ai/mem0/blob/main/docs/core-concepts/how-it-works.mdx)
  extracts memories and supports explicit corrections. Its current algorithm and
  older published update behavior differ, so v2 must specify its own update
  semantics rather than assume a library handles supersession.
- [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/feat/server_team/MemoryProxy/README.md)
  demonstrates automatic injection and write-back. v2 uses hooks rather than
  routing every model request through a proxy.
- [Hindsight](https://aclanthology.org/2026.acl-demo.27/) separates retain,
  recall and reflect and models time and provenance. v2 starts with retain and
  recall, and keeps occurrence time distinct from recording time; it does not
  need a full graph or a separate reflection subsystem to prove the loop.

The resulting contract and measurable acceptance criteria are in
[`2026-12-01-v2-spec.md`](2026-12-01-v2-spec.md).
