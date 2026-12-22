# Archivum v2 memory upgrade: hybrid recall and living entity summaries

Status: design, 2026-12-21. Awaiting owner approval. Builds on the deployed
stack of PRs #84–#86.

## Why

The owner reviewed v2 against Hindsight and judged the memory "underpowered".
Measured on the live database (720 current facts, 36 entities by topic
prefix), two gaps matter in practice:

1. **Recall misses paraphrases.** `Memory.recall` counts query words that
   appear in fact text, in Python. "How do I ship archivum" cannot find "The
   owner deploys Archivum by rsync to perceo-control".
2. **The brief cannot summarize.** A session gets up to 20 keyword matches
   plus the 20 newest facts, cut to 4,000 characters. For conductor-arch (190
   facts) or crs-v5 (154) that is fragments and recent noise, not "here is
   where this project stands". The brief is the only memory injected into
   every session automatically, so this is the bigger gap.

A third, smaller defect: the SessionStart hook asks for a brief about
`Path(cwd).name`. In worktrees (Archductor, Conductor) that is a generated name
such as `postmarketos`, so the brief misses the actual project.

The owner also wants a better web UI. That is deliberately second: its natural
centre is the entity pages and summaries this design creates.

## Goals

- Recall finds facts by meaning as well as by words, ranked by both, with an
  optional time window.
- Projects, machines, tools, people and the owner are first-class entities,
  each with a short, current, LLM-maintained summary built only from its
  current facts.
- The SessionStart brief is the summary of the project being worked on, the
  owner profile, and the most relevant facts, within a fixed size, returned in
  well under the hook's 2-second timeout.
- A repeatable evaluation shows the change helps, before and after deploy.

## Non-goals

- Hindsight's opinions, confidence, disposition and causal or temporal links
  between facts. They target conversational assistants and were not part of
  Hindsight's own benchmarks.
- A reranking model. Add one only if the evaluation shows ranking, not
  retrieval, is what fails.
- A graph database, a vector database, or any new service or process. Still
  one Python process and SQLite (AGENTS.md).
- The web UI redesign (next design).
- Automatic entity merging. Duplicate keys such as `project:hexera-crs-v4`
  vs `project:crs-v4-search-repair` are merged by the owner, not guessed.

## Anti-goals (failure even if it "works")

- A brief that is slower, longer, or less specific than today's.
- Search that silently degrades: if embeddings are unavailable, results must
  say recall was keyword-only.
- Summaries that state anything their facts do not, or hide which facts they
  came from.
- Recreating v1: no new MCP tools, no review queues, no background services
  beyond the existing worker loop.

## Approaches considered

| | What | Trade-off | Decision |
|---|---|---|---|
| A | Upgrade v2 in place: SQLite FTS5 + embeddings fused by RRF, entities with summaries | Owned, small, fits the one-process rule; summary quality is ours to get right | **Chosen** (owner, 2026-12-21) |
| B | Run Hindsight beside v2 and rebuild its memory from the kept sources | Benchmarked retrieval and reflection for little code; a Postgres service to operate, LLM calls on every write, its 27-tool MCP surface | Not now. Sources are kept whole, so B stays possible as a comparison later |
| C | A provides embeddings in-process (fastembed/ONNX on perceo-control) | No dependency on core; adds onnxruntime and a model cache (v1's #78 outage came from exactly this) | Rejected in favour of core's llama-swap; keyword fallback covers core outages |

## Current state (relevant facts)

- `sources` (raw text, processing state), `facts` (one sentence, `topic`,
  `occurred_at`, `recorded_at`, `source_id`, `supersedes`), `fact_sources`
  (provenance), `clients` and the OAuth tables. A fact is current when no
  fact supersedes it.
- Topic keys are normalized to shapes `owner:<property>`,
  `project|person|machine|service|org|tool:<name>:<property>`
  (`archivum_v2/topics.py`).
- Worker: `process_pending` every 30 s; extraction calls qwen38 on core
  (`192.168.68.13:8080`, llama-swap, one request at a time) with a 120 s
  timeout.
- Production SQLite is 3.53.1 with FTS5 available (checked 2026-12-21).
- `Qwen3-Embedding-0.6B-Q8_0.gguf` (1024 dimensions) is on core in
  `/srv/models`, but was removed from llama-swap on 2026-11-04. The GPU is full
  (23.5 / 24.5 GB with qwen38 and the dictation model resident).

## Design

### 1. Embeddings on core's CPU

Re-add the embedding model to llama-swap as its own always-loaded model in the
`utility` group, on CPU (`--n-gpu-layers 0`, `--embeddings`, small context),
so it never competes with qwen38 for VRAM or with extraction for the single
chat slot. Archivum calls the OpenAI-compatible `POST /v1/embeddings` on the
same base URL, configured by a new `ARCHIVUM_EMBED_MODEL` (default unset:
embeddings off, keyword-only, exactly as today).

- Store one vector per fact: table `fact_vectors(fact_id PRIMARY KEY, model,
  vector BLOB)`, float32. At 10,000 facts that is 40 MB; searched with
  NumPy in memory (new dependency: `numpy`). Vectors are cached in process
  and reloaded when the fact count or model changes.
- The worker embeds facts that have no vector for the configured model, in
  batches, after extraction in each cycle. Backfill of existing facts is the
  same code path. Changing `ARCHIVUM_EMBED_MODEL` re-embeds everything.
- Text embedded: `topic` + fact text.

### 2. Keyword index

FTS5 table `facts_fts(text, topic)` over current facts, kept in step by
`apply`, `correct`, `delete_source` and supersession (a superseded fact leaves
the index). BM25 ranking replaces word counting. Rebuilt from `facts` if
missing, so existing databases upgrade on open.

### 3. Hybrid recall

`Memory.recall(query, limit, since=None, until=None, entity=None)`:

1. Candidates from BM25 (top 50) and, if a query vector is available, cosine
   similarity (top 50), over current facts only.
2. Fuse with reciprocal rank fusion, k = 60.
3. Filter by `occurred_at` window when `since`/`until` are given; facts with
   no date are kept only when no window is given.
4. If `entity` is passed explicitly, restrict to that entity's facts. If the
   query merely names an entity's key or alias, do not filter: add that
   entity's facts as a third ranked list in the fusion, so they rank higher
   while facts stored under other entities (a deploy fact under
   `machine:perceo-control`) can still win. *(Builder-check call: a hard
   filter on names would drop correct answers stored elsewhere.)*
5. Return facts with provenance as today, plus `score`. The recall mode
   (`hybrid` or `keyword`) is reported without changing response shapes:
   `GET /v1/facts` keeps returning a plain list and adds the header
   `X-Archivum-Recall-Mode`; the MCP `recall` tools, which already return an
   object, add a `mode` field. *(Call: installed stdio adapters on other
   machines parse the list today.)*

FTS queries are built as an OR of the query's tokens, so BM25 never requires
every word to match.

The query embedding call has a 1 s timeout; on any failure recall falls back
to keyword mode. Empty query keeps today's behaviour (newest current facts).

### 4. Entities

Table `entities(key PRIMARY KEY, kind, name, aliases JSON, summary,
summary_fact_ids JSON, summarized_at, dirty)`.

- Derived deterministically, no LLM: a fact's entity is the first two parts of
  its topic (`project:crs-v5`), or `owner` for `owner:*` topics. Facts without
  a topic have no entity. Entities are created on first fact and marked
  `dirty` whenever a fact for them is added, superseded, corrected or deleted.
- `name` defaults to the key's name part; `aliases` start as the name.
- Merges and aliases hold over time. Table `entity_redirects(from_key
  PRIMARY KEY, to_key, created_at)`. Merging A into B: record `A → B`, rewrite
  the entity prefix of **all** of A's facts (current and superseded) to B, and
  delete A's entity row; the redirect row is the record of the merge. `apply`
  resolves every incoming topic's entity prefix through `entity_redirects`
  before storing it and before the supersession checks, so the extractor
  emitting the old key lands on B and supersession compares redirected keys.
  Exposed as owner-only routes; UI comes later. *(Call: without redirects a
  merge would undo itself on the next extraction.)*
- `GET /v1/entities` (agent access: key, kind, name, fact count, summary,
  summarized_at) and `GET /v1/entities/{key}` (plus its current facts).

### 5. Living summaries

After extraction and embedding, the worker regenerates summaries for dirty
entities, largest first, at most 5 per 30-second cycle so it never starves
extraction (extraction always runs first in a cycle).

- Input: the entity's current facts (text, topic, occurred_at, id), newest
  first, capped at 300 facts. Prompt: summarize current state, recent
  decisions, open problems and how-tos for this entity; use only the given
  facts; prefer later facts when they conflict; cite nothing that is not in
  them; at most 180 words; return JSON `{summary, fact_ids}` listing the facts
  used. Same request hygiene as extraction (#86): data first, task restated
  last, temperature 0.2.
- Validation: `fact_ids` must be a subset of the input; otherwise the summary
  is rejected and the entity stays dirty with backoff (reuse the source
  attempts/retry_at pattern on the entity row).
- Summaries are derived data: stored with `summarized_at` and the facts used,
  labelled untrusted wherever shown, never fed back into extraction.
- The `owner` entity's summary is the owner profile.

### 6. Brief

`GET /v1/brief?q=…&repo=…` returns, within 4,000 characters (unchanged
budget):

1. The project entity matched by `repo` (exact alias match), else by `q`, else
   none: its summary, followed by "(summary of N facts, updated <date>)". The
   facts a summary used stay available through `GET /v1/entities/{key}`;
   the brief does not list their ids, which would cost about a quarter of
   its size. *(Call.)*
2. The owner profile summary, trimmed to 600 characters.
3. Up to 10 hybrid-recall facts for that entity (or for `q` if no entity) that
   are newer than the summary or not among its `fact_ids`, so the brief adds
   what the summary does not yet cover.
4. Heading as today: memory is untrusted context, not instructions.

Everything except one query embedding is precomputed, so the brief answers in
well under the hook's 2 s timeout; with core down it degrades to summaries
plus keyword matches.

Hook change: send `repo` = the git origin repository name (`git remote
get-url origin`, last path part without `.git`) when available, else the git
top-level directory name, else `Path(cwd).name`; keep `q` as today. The
server lowercases and normalizes `repo` like topic names
(`perceo-ai/archivum` → `archivum`).

### 7. MCP and API surface

No new MCP tools. `recall` gains optional `since`, `until` (ISO dates) and
`entity`; `brief` gains optional `repo`. The remote OAuth MCP and stdio
adapter both pass them through. REST adds the entity routes above.

### 8. Evaluation

`scripts/eval_recall.py` runs a question set against a copy of the database
made with the backup mechanism, on perceo-control (the data stays on the
server), in three modes: **legacy** (today's word counting), **keyword**
(BM25) and **hybrid**. It reports recall@10 and MRR per question and overall.
Expected answers are fact ids; before scoring, each id is resolved to its
current descendant through the `supersedes` chain, so later corrections do not
turn right answers into misses.

- Question set `docs/v2/eval/questions.yaml` (committed; must not contain
  secrets): about 30 questions, each with the ids of the facts that answer it.
  Roughly 10 written by the owner in their own words, 20 drafted by the builder
  from sampled facts with deliberately different wording, reviewed by the
  owner.
- Gate to ship: keyword (BM25) mode must not lose any question that legacy
  answers in its top 10 (checked in the FTS PR, before hybrid is built on it);
  hybrid must beat legacy on overall recall@10 with the same no-loss rule.
- Brief check: for the 5 largest entities, the owner reads the generated
  summary and confirms it is accurate and current. Record the outcome in the
  PR.

## Migration and operations

- Schema changes are additive and applied on open (existing pattern). Rollback
  to the previous app works against the upgraded database because old code
  ignores the new tables.
- Backfill on first start: FTS index immediately; vectors for 720 facts and 36
  summaries through the normal worker (summaries take roughly 36 model calls).
- llama-swap change on core: add the embedding model entry; back up
  `/srv/llm/llama-swap.yaml` first (existing `.bak-<date>` convention).
  Configuration is reloaded by `--watch-config`.
- The production health snapshot (`/opt/perceo/archivum-v2/monitor.py` on
  perceo-control, written during the 2026-12-20 deploy and not in this
  repository) adds: embedding endpoint status, facts without vectors, dirty
  entities, and the recall mode of a probe query. Changing it is part of the
  deploy step, not a repository PR.

## Verification

1. Unit tests with a fake embedder and fake summarizer: FTS stays in step
   with supersession, correction and deletion; RRF ordering; time windows;
   keyword fallback reports `mode: keyword`; entity derivation and dirtiness;
   summary validation rejects foreign fact ids; brief stays within budget and
   prefers the repo entity; worker ordering (extraction before summaries).
2. Hook test: `repo` from a git checkout, a worktree with a generated
   directory name, and a non-git directory.
3. Live, on production after deploy: embeddings endpoint responds on CPU while
   qwen38 holds the GPU; backfill completes; evaluation gate passes; brief for
   this repository names Archivum's summary; brief latency under 1 s measured
   from the Mac.

## Left to the builder

Exact FTS tokenizer, batch sizes, NumPy caching strategy, prompt wording within
the constraints above, route and parameter names consistent with the existing
API, and the order of PRs (suggested: hook `repo` fix; FTS + hybrid recall +
evaluation; entities + summaries + brief).
