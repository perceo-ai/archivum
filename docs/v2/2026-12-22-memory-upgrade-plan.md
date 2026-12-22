# Memory Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Hybrid recall (BM25 + embeddings, RRF) and entities with LLM-maintained summaries that feed a repo-aware brief.

**Architecture:** Everything stays in the one FastAPI process and SQLite file. FTS5 and a `fact_vectors` table sit beside `facts`; embeddings come from core's llama-swap over HTTP. Entities are derived from topic prefixes; the existing 30 s worker gains embedding and summary steps after extraction.

**Tech Stack:** Python 3.12+, FastAPI, SQLite FTS5, NumPy (new), httpx, pytest.

**Spec:** `docs/v2/2026-12-21-memory-upgrade-design.md`

## Global Constraints

- One Python process and SQLite; no new services (AGENTS.md).
- No new MCP tools. `GET /v1/facts` keeps returning a JSON list; the mode goes in header `X-Archivum-Recall-Mode`.
- Brief: at most 4,000 characters; owner profile trimmed to 600; at most 10 extra facts; must answer well under the hook's 2 s timeout.
- RRF k = 60; BM25 and vector candidates top 50 each; query-embedding timeout 1 s.
- Summaries: at most 180 words, at most 300 input facts, at most 5 per worker cycle, temperature 0.2, task restated after the data.
- `ARCHIVUM_EMBED_MODEL` unset means keyword-only, behaving as before.
- Tests use synthetic data and fake embedder/summarizer; no network.

## Review Focus

1. Query with only punctuation or FTS operator characters (`"`, `*`, `NEAR`, `-`) must not raise; it is tokenized and quoted.
2. Embedding endpoint down or slow during the brief: brief still returns within budget in keyword mode.
3. A fact superseded or a source deleted must leave both the FTS index and the vector cache; recall never returns non-current facts.
4. Summarizer returns fact ids not in its input, or no JSON: summary rejected, entity stays dirty with backoff, worker continues.
5. Repo names with owner prefix, `.git` suffix, upper case or an SSH remote (`git@github.com:perceo-ai/archivum.git`) all resolve to `archivum`.

---

### Task 1: Hook sends the repository name

**Files:** Modify `archivum_v2/hooks.py` (`main`), `archivum_v2/api.py` (`/v1/brief` accepts `repo`). Test: `tests/test_hooks.py`.

**Produces:** `repo_name(cwd: str) -> str | None` in `hooks.py`; brief request sends `params={"q": ..., "repo": ...}`.

- [ ] Test `test_repo_name_prefers_origin_then_toplevel_then_none`: a temp git repo with `origin` set to `git@github.com:perceo-ai/Archivum.git` → `"archivum"`; a worktree directory `postmarketos` of that repo → `"archivum"`; a repo without remote in dir `garden` → `"garden"`; a non-git dir → `None`. Includes the HTTPS form `https://github.com/x/y.git` → `"y"`.
- [ ] Implement with `git -C cwd remote get-url origin` then `git rev-parse --show-toplevel`, each with a 1 s subprocess timeout; lowercase, strip `.git`, last path segment after `/` or `:`.
- [ ] `/v1/brief` takes optional `repo` (unused until Task 6). Run full suite; commit.

### Task 2: FTS5 keyword recall

**Files:** Modify `archivum_v2/memory.py`. Test: create `tests/test_search.py`.

**Produces:** `Memory.recall(query="", limit=20, since=None, until=None, entity=None, mode="auto") -> list[dict]` (facts gain `score`); `Memory.last_recall_mode: str`; `Memory.recall_legacy(query, limit)` (today's algorithm, kept for evaluation); `Memory.keyword_ranked(query, limit=50) -> list[str]` (fact ids).

- [ ] Tests: `test_keyword_recall_finds_any_word_and_ranks_by_bm25`; `test_superseded_corrected_and_deleted_facts_leave_the_index`; `test_operator_characters_in_query_are_safe` (queries `'"'`, `'a* NEAR -b'`, `'::'`, `''`); `test_time_window_filters_by_occurred_at` (undated facts excluded only when a window is given); `test_index_is_rebuilt_for_existing_databases` (create facts, drop `facts_fts`, reopen `Memory`).
- [ ] Implement: `facts_fts` FTS5 table (`fact_id UNINDEXED, text, topic`), populated for current facts in `apply`, removed on supersession/`correct`/`delete_source`, rebuilt in `__init__` when row counts differ. Query = OR of double-quoted `\w+` tokens. `mode="auto"` uses hybrid when an embedder is attached (Task 3), else keyword.
- [ ] Run suite (existing recall tests must still pass); commit.

### Task 3: Embeddings and hybrid fusion

**Files:** Create `archivum_v2/search.py`. Modify `memory.py`, `api.py` (worker step, header), `oauth.py` and `mcp_server.py` (`since`, `until`, `entity`, `mode`), `pyproject.toml`/`uv.lock` (numpy). Test: `tests/test_search.py`.

**Produces:** in `search.py`: `class Embedder(base_url, api_key, model, timeout=1.0)`, `__call__(texts: list[str], timeout=None) -> list[list[float]]`; `rrf(rankings: list[list[str]], k=60) -> list[tuple[str, float]]`; `class VectorIndex` (`load(memory)`, `search(vector, limit=50) -> list[str]`). `Memory.attach_embedder(embedder)`; `Memory.facts_without_vectors(model, limit) -> list[dict]`; `Memory.store_vectors(model, pairs)`; `embed_pending(memory, embedder, batch=32)` in `api.py`.

- [ ] Tests (fake embedder mapping words to fixed vectors): `test_hybrid_recall_finds_a_paraphrase_keyword_misses`; `test_rrf_orders_by_combined_rank` (exact expected order for two small lists); `test_unreachable_embedder_falls_back_to_keyword_and_says_so` (`last_recall_mode == "keyword"`, header `X-Archivum-Recall-Mode: keyword`); `test_superseded_fact_drops_out_of_vector_results`; `test_worker_embeds_new_facts_after_extraction`; `test_named_entity_boosts_but_does_not_filter` (query naming `archivum` still returns a matching `machine:perceo-control` fact); `test_explicit_entity_filters`; `test_mcp_recall_passes_window_and_reports_mode`.
- [ ] Implement. Embedding text = `f"{topic or ''} {text}"`. Vectors stored float32 little-endian, normalized; cosine = dot. `VectorIndex` reloads when `(count, max rowid, model)` changes. Recall: rankings = [BM25 ids, vector ids, named-entity fact ids by recency]; fuse; filter current/window; top `limit`.
- [ ] Run suite; commit.

### Task 4: Evaluation

**Files:** Create `scripts/eval_recall.py`, `docs/v2/eval/questions.yaml`. Test: `tests/test_eval.py`.

**Produces:** `evaluate(memory, questions, modes=("legacy","keyword","hybrid"), k=10) -> dict` with per-question rank and overall recall@k and MRR; `resolve_current(memory, fact_id) -> str` following `supersedes` forward.

- [ ] Tests: `test_expected_ids_follow_supersession`; `test_metrics_on_a_tiny_fixture` (exact recall@10 and MRR values).
- [ ] Draft 30 questions from the production database (read-only on perceo-control), worded differently from their facts, covering the largest entities and at least 5 time-scoped questions. No secrets.
- [ ] Commit. (The gate runs in Task 8 against production.)

### Task 5: Entities and redirects

**Files:** Create `archivum_v2/entities.py`. Modify `memory.py` (hooks in `apply`, `correct`, `delete_source`), `api.py` (routes). Test: `tests/test_entities.py`.

**Produces:** `entity_key(topic: str | None) -> str | None` (`owner:*` → `"owner"`, `kind:name:prop` → `"kind:name"`); tables `entities(key, kind, name, aliases, summary, summary_fact_ids, summarized_at, dirty, attempts, retry_at)` and `entity_redirects(from_key, to_key, created_at)`; `Memory.entities() -> list[dict]` (with fact counts); `Memory.entity(key) -> dict | None` (with current facts); `Memory.merge_entity(from_key, to_key)`; `Memory.add_alias(key, alias)`; `Memory.resolve_entity(name) -> str | None` (key or alias, normalized); routes `GET /v1/entities`, `GET /v1/entities/{key}` (agent), `POST /v1/entities/{key}/merge`, `POST /v1/entities/{key}/aliases` (owner).

- [ ] Tests: `test_entities_are_derived_and_marked_dirty`; `test_merge_rewrites_all_facts_and_redirects_new_ones` (after merge, applying a fact with the old key lands on the target and can supersede a target fact with the same property); `test_alias_resolves_repo_names`; `test_existing_databases_get_entities_backfilled`; route auth tests (agent cannot merge).
- [ ] Implement; run suite; commit.

### Task 6: Summaries and the new brief

**Files:** Modify `archivum_v2/entities.py` (`Summarizer`), `api.py` (worker step, `brief_text`), `extraction.py` (share request helper if needed). Test: `tests/test_entities.py`, `tests/test_api.py`.

**Produces:** `class Summarizer(base_url, api_key, model, extra_body=None)`, `__call__(entity: dict, facts: list[dict]) -> dict` returning `{"summary": str, "fact_ids": list[str]}`; `summarize_dirty(memory, summarizer, limit=5)`; `brief_text(memory, q="", repo=None) -> str`.

- [ ] Tests: `test_summary_rejects_foreign_fact_ids_and_backs_off`; `test_summarize_dirty_runs_largest_first_and_at_most_five`; `test_worker_extracts_before_summarizing`; `test_brief_leads_with_repo_entity_summary_then_owner_then_uncovered_facts`; `test_brief_stays_within_4000_characters` (huge summaries); `test_brief_falls_back_when_no_entity_matches`; `test_brief_survives_embedder_failure`.
- [ ] Implement per design §5–§6. Remote and stdio `brief` tools pass `repo`.
- [ ] README: entities, summaries, `ARCHIVUM_EMBED_MODEL`, recall parameters. Run suite; commit; open PR stacked on #86.

### Task 7: Production embedding model

**Files:** core `/srv/llm/llama-swap.yaml` (backup to `.bak-20261222-pre-embed`).

- [ ] Add `qwen3-embed`: `/srv/models/Qwen3-Embedding-0.6B-Q8_0.gguf`, `--embeddings --pooling last --n-gpu-layers 0 --ctx-size 2048 --threads 4`, `ttl: 0`, in a group that does not evict qwen38.
- [ ] Verify: `POST /v1/embeddings` returns 1024-d vectors while qwen38 stays loaded (`/running` lists both) and GPU memory is unchanged.

### Task 8: Deploy, backfill, gate, monitor

- [ ] Backup DB and app (`app.prev-20261222-pre-upgrade`); rsync; `uv sync --locked --no-dev`; set `ARCHIVUM_EMBED_MODEL=qwen3-embed`; restart.
- [ ] Wait for backfill: facts without vectors → 0; dirty entities → 0 (or only backing-off ones, investigated).
- [ ] Run `scripts/eval_recall.py` on a backup copy on perceo-control. Gate: keyword loses nothing legacy found; hybrid beats legacy recall@10 and loses nothing. If it fails, set `ARCHIVUM_EMBED_MODEL` empty and report.
- [ ] Brief for this repo from the Mac (`repo=archivum`) leads with Archivum's summary; time 5 requests, each under 1 s.
- [ ] Extend `/opt/perceo/archivum-v2/monitor.py`: embed endpoint status, facts without vectors, dirty entities, probe recall mode.
