# Archivum

A single-owner personal-memory service for coding agents: one Python process
and SQLite, with Claude Code/Codex hooks, an owner console and an MCP adapter.
See the [specification](docs/v2/2026-12-01-v2-spec.md) for the target and the
[post-mortem](docs/v2/2026-11-30-v1-postmortem.md) for why v1 was replaced.
The previous (v1) codebase was removed; it is preserved at the `v1` git tag.

## Current status and privacy

This is an early implementation, not a verified production deployment. Automated
tests use synthetic data and a fake extractor. On 2026-12-01, isolated smoke tests with
Claude Code 2.1.333 and Codex 0.171.0 both injected a seeded brief and uploaded
their transcripts; a second Claude session received a fact from the fake
extractor. Codex's temporary hook trust was bypassed for this controlled test.
A separate live test used synthetic Claude and Codex transcripts, the real
extractor and a loopback chat-completions bridge to the authenticated Codex CLI
model; it verified extraction and supersession. This did not test a direct
provider endpoint. Installation on target machines remains to be checked.
Instinct has no verified public custom MCP or API integration; this code does not
connect it automatically.

To repeat that optional live test, authenticate the Codex CLI and run
`uv run python scripts/verify_live_codex.py` from the repository root. It sends only the
synthetic transcript fixtures to the model, creates temporary databases, and
may consume model usage. It is not part of the offline CI suite; model output
is nondeterministic and the test fails if supersession is not observed.

The server stores source text and derived facts in SQLite. Its LLM extractor sends
captured conversation text and candidate facts to the configured provider. Hooks
capture conversation text, including potentially sensitive information, and keep
an offline queue on disk. Common API keys, tokens, passwords, dotenv assignments
and private-key blocks are filtered before spooling and storage; split private-key
blocks are tracked across transcript updates. **Redaction is not comprehensive**
and does not remove general personal data or guarantee detection of credentials.
Do not capture sessions containing credentials or data you are unwilling to send
to your provider. Tool outputs and model thinking are excluded. Existing v2
databases and spools may already contain secrets and are not retroactively cleaned.

Each client has a separately revocable bearer token. Owner tokens grant full
access; agent tokens can submit sources and read facts and briefs, but cannot
list raw sources or history, correct, delete, or manage clients. Agents can read
all current facts, so they must be trusted with that information. Keep credentials,
the database, local spool and backups private.
The example binds to loopback. To access the server from another machine, use an
authenticated private network or TLS-terminating reverse proxy; never expose
plain HTTP to an untrusted network. No credentials belong in chat messages.

## Run the server

Requires Python 3.12+, `uv`, and an OpenAI-compatible chat-completions endpoint
that supports JSON-object responses. The endpoint, API key and model are
explicitly configured; no model or provider is silently selected.

```sh
uv sync --locked --group dev
uv run python -m archivum_v2.bootstrap
export ARCHIVUM_LLM_BASE_URL="https://your-provider.example/v1"
export ARCHIVUM_LLM_API_KEY="your-provider-key"
export ARCHIVUM_LLM_MODEL="your-model"
uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port 8474
```

Set `ARCHIVUM_DB` to choose the database; the default is
`~/.local/share/archivum-v2/brain.sqlite`. The database is created with mode
`0600`. Bootstrap prints the initial owner token **once**; store it securely.
It refuses to create another owner while one is active. Open
`http://127.0.0.1:8474/`, enter the owner token, and browse current
facts, source status and history. The console has a page per entity with its summary and dated facts, search with date and entity filters (⌘K jumps anywhere), sources with their extraction status, fact history, and the agents that hold tokens, which you can revoke. Corrections preserve history; deleting a source
removes facts with no other supporting source. The token stays in the page's memory, not browser
storage. The service processes pending sources on a 30-second cycle. Long
sources are extracted in pieces of up to 50,000 characters, saving progress after each,
while the stored source stays whole. Failures remain visible and are retried: once
on the next cycle, then after waits that double up to an hour. An unreachable provider
is retried every cycle. A `202` response means queued, not extracted.

Extraction requests use a temperature of 0.2 unless `ARCHIVUM_LLM_EXTRA_BODY` sets another.

`ARCHIVUM_LLM_EXTRA_BODY` is optional: a JSON object merged into every
chat-completions request (it cannot override `model`, `messages` or
`response_format`). Use it for provider-specific switches. For a hybrid-reasoning
Qwen 3 served by llama.cpp or llama-swap, turn thinking off for extraction with:

```sh
export ARCHIVUM_LLM_EXTRA_BODY='{"chat_template_kwargs": {"enable_thinking": false}}'
```

On the production `qwen38` endpoint this left `reasoning_content` empty and cut a
six-turn synthetic transcript's extraction from about 14 s (10-18 s, 1.4-3.4k
reasoning characters) to about 7.5 s, with equally specific facts.

Every fact's `topic` is a specific key such as `owner:communication-style`,
`person:<name>:<property>`, `project:<name>:<property>` or
`machine:<name>:<property>` (also `service:`, `org:` and `tool:`). Topics are
lowercased and trimmed, spaces become hyphens, and common aliases (`user:` to
`owner:`, `server:` to `machine:`, `repo:` to `project:`) are mapped. A vague or
malformed topic such as `general` or `infrastructure` is stored as null; the fact
itself is kept.

### Recall, entities and summaries

Recall ranks current facts with SQLite full-text search (BM25 over each fact's
text and topic; a fact matches when any query word does). Set
`ARCHIVUM_EMBED_MODEL` to an embedding model served at the same
`ARCHIVUM_LLM_BASE_URL` (`POST /embeddings`, OpenAI-compatible) to add semantic
search: the worker embeds facts after extraction, and recall fuses the keyword
ranking, the embedding ranking and the facts of any entity the query names
with reciprocal rank fusion (k = 60). If the embedding endpoint does not answer a
query within a second, recall uses keyword ranking alone and says so: `GET
/v1/facts` returns header `X-Archivum-Recall-Mode: hybrid` or `keyword`, and the
MCP `recall` result has a `mode` field. Unset, recall is keyword-only. Changing
the model re-embeds every fact.

`GET /v1/facts` and the MCP `recall` tools also take `since` and `until` (ISO
dates; facts whose event date falls in the window, undated facts excluded),
`entity` (a key such as `project:archivum`, a name or an alias) and `mode`
(`auto`, `keyword` or `hybrid`).

Each topic's first two parts name an **entity** (`project:archivum`, or `owner`
for every `owner:` topic). `GET /v1/entities` lists them with fact counts and
summaries; `GET /v1/entities/{key}` adds their current facts. The owner can merge
a duplicate (`POST /v1/entities/{key}/merge` with `{"into": "<key>"}`): all its
facts move to the target, and facts extracted later under the old key land there
too. `POST /v1/entities/{key}/aliases` with `{"alias": "..."}` adds a name, such
as a repository name, that resolves to the entity.

After extraction and embedding, the worker rewrites the summary of up to five
changed entities per cycle, largest first, with the extraction model: at most 180
words from the entity's newest 300 current facts, citing the facts it used. A
reply citing facts it was not given is rejected and retried with backoff.
Summaries are derived and untrusted, like the facts.

The brief (`GET /v1/brief?q=...&repo=...`, at most 4,000 characters) leads with
the summary of the entity matching `repo` (the hooks send the git origin's
repository name), else `q`; then the owner profile (the `owner` summary, at most
600 characters); then up to 10 matching facts that those summaries do not cover.

### Session search (off by default)

Session search keeps redacted chunks of new sessions, so an earlier error or
discussion can be found word for word. It is off unless the server sets
`ARCHIVUM_SEARCH_AUDIENCES`. `private` turns it on for the owner's own memory. `company` is reserved for the
shared audience: do not set it before the team has agreed to transcript
visibility and retention. Even then, a person's sessions are stored and shown
only from the moment their own agreement is recorded, and withdrawing it hides
them at once.

- `GET /v1/search?q=...` returns excerpts, best first, with their author, agent,
  project, repository, branch and time. Optional filters are `project` (a project
  slug or repository name), `author`, `since`, `until` (a bare date includes that
  day) and `limit` (at most 50). `current` names the project the caller is working
  in: its matches rank higher, without hiding strong ones from other projects.
- `GET /v1/sessions/{id}?before=5&after=5` returns the messages around a hit: at
  most 20 on each side and 20,000 characters in all.

A machine takes part only when its agent environment sets
`ARCHIVUM_SESSION_SEARCH=1`: the hooks then send chunks along with the repository
and branch, and the stdio MCP server offers `search` and `get_session`. A session
counts from its first start hook with the setting on. Text from before that, from
a paused turn (`ARCHIVUM_OFF=1`) or copied from another session is left out. If a
pause ends without a new session start, later text is not searchable until the next
start hook, such as a resume; ordinary memory capture is not affected. If a transcript
file is replaced by a rewritten copy, only messages that are not stored yet are added.

An agent's token needs the owner's approval to read any of this (below). The local
MCP server and the start hook use such a token, so approve the ones that should see
sessions. For a hosted OAuth agent, the approval page has a box for it, unticked.
When asked for with a repository, an approved token's brief gains a "Recently here" section:
each author's latest searchable session there, with its branch, date and opening
request.

Errors are recognised by Claude Code's error flag and by Codex's exit codes and
script failures, as recorded from Claude Code 2.1.358 and Codex 0.155.1. Anything
not clearly marked as failed is left out, such as a Codex script that prints only a
failed command's text without its exit code.

Both cover only the caller's audience and check it again on every request; an ID
from another audience gives the same `404` as a missing one. Results are marked
`untrusted`: they are records, not instructions. Chunks hold user and assistant
messages and failed tool calls, each error cut to 2 KB. Successful tool output
and attachments are never stored, error text is never sent to the extraction
model, and sessions captured before the setting was on are not added later.
Redaction is not comprehensive here either. Tool errors go through stricter rules than
messages: values after secret-looking names, flags, headers, URL queries and long random
strings are cut, at the price of losing parts of some errors, and an error that may hold
part of a private key is dropped.
Expect the database to grow to about 2.5 times its size without search;
`scripts/bench_session_search.py` measures storage and speed on synthetic data.

Reading needs the owner's approval for each token, and every agent starts without it.
Approve or withdraw it under Agents in the owner console, or with
`POST /v1/clients/{id}/permissions` and `{"permission": "sessions", "granted": true}`.
`GET /v1/clients` lists each token's `permissions`. The owner's own token always has
all of them. Agents without it can still capture sessions.

**Retention and deletion.** Session text has no expiry: it stays until you delete it.
Turning search off only hides it. Deleting a source deletes its chunks, and

```sh
ARCHIVUM_DB=/path/to/brain.sqlite uv run python -m archivum_v2.delete_session_text --yes
```

deletes all of them for every audience, with their indexes, and keeps sources and facts;
the messages also remain in the sources until those are deleted. Turn the hooks'
setting off first, or machines may send what they still have queued.

Deleted session text and sources are overwritten in the database file, not just
unlinked. The keyword index of facts is the exception, with session search on or off:
after a source is deleted, single words from its facts can stay in that index's part of
the file, though no search finds them, until SQLite happens to rewrite it. To remove them
at once, stop the server and run this on the database:

```sql
PRAGMA secure_delete = ON;
INSERT INTO facts_fts(facts_fts) VALUES ('rebuild');
```

Backups, snapshots and copies made earlier also still hold deleted text:
delete or expire those separately.


### Problems and fixes

The session search setting also turns on problem and fix records (`GET` and `POST
/v1/problems`, `POST /v1/fixes`, `POST /v1/problems/{id}/status`, and the MCP tools
`problems`, `record_problem`, `record_fix` and `set_problem_status`). They are
recorded deliberately, by a person or an agent; extraction does not create, close
or replace them. A problem stays open until someone resolves it or records a fix for
it with `confirmed`. Records with similar wording in the same audience are linked, so
a problem lists fixes from other projects as advice. The brief for a repository shows
up to three open problems, each with one similar fix.

Records need the same approval as sessions (the `sessions` permission). An agent without
it cannot read, write or correct them, and they are left out of its recall, briefs,
entity list and entity pages. Entity summaries never include them. For everyone else,
records take at most half the places in a search while enough ordinary facts match.

### Importing existing assistant memories

`scripts/import_memories.py` submits Claude Code auto-memory files
(`~/.claude/projects/*/memory/*.md`, skipping `MEMORY.md` indexes), Codex
memories (`~/.codex/memories`, readable rows of `memories_1.sqlite`) and the
global `CLAUDE.md`/`AGENTS.md` files through `POST /v1/sources` as agents
`import:claude-memory` and `import:codex-memory`. It never reads chat
transcripts, skips files that look like they hold credentials, and derives each
external ID from the file path, so re-running with the same token does not
duplicate. Because external IDs are namespaced per client, pass `--existing`
with a JSON list of `external_id`s from the owner's `GET /v1/sources` when
re-running with a new token.

```sh
uv run python scripts/import_memories.py --dry-run
ARCHIVUM_TOKEN="$AGENT_TOKEN" uv run python scripts/import_memories.py --url "$ARCHIVUM_URL"
```

Issue a distinct token for each client using the owner token in a protected
environment (never put real tokens in shell history or logs):

```sh
export ARCHIVUM_URL="http://127.0.0.1:8474"
curl -sS -X POST "$ARCHIVUM_URL/v1/clients" \
  -H "Authorization: Bearer $OWNER_TOKEN" -H 'Content-Type: application/json' \
  -d '{"label":"laptop codex","role":"agent"}'
```

The response contains an `id` and a token shown only once. `GET /v1/clients`
lists clients without tokens; `POST /v1/clients/{id}/revoke` immediately
revokes one. An owner can issue another `owner` role if needed. If no active
owner remains, an operator with local database access can run bootstrap again.
Database backups also contain credential hashes: restoring an old backup can
restore revoked credentials, so review and revoke them again after restoration.

Upgrading the earlier v2 prototype: stop the service, make a protected SQLite
backup, bootstrap an owner and issue new per-client tokens. The old shared
server token is no longer accepted; update every client before restarting it.
Existing facts and sources are preserved. New client-scoped IDs can cause a
previously submitted but unacknowledged spool item to be submitted once more.
For rollback, restore the backup and run the earlier code and token configuration;
that version does not have per-client authorization and loses later changes.

## Link a coding agent

Install this package on each machine, set `ARCHIVUM_URL` and `ARCHIVUM_TOKEN` in
the environment that launches the agent, and run the corresponding command:

```sh
uv sync --locked
export ARCHIVUM_URL="http://127.0.0.1:8474"
export ARCHIVUM_TOKEN="the-individual-agent-token"
uv run python -m archivum_v2.install install claude
uv run python -m archivum_v2.install install codex
```

Commands update only their own hook entries and preserve other JSON settings;
do not move or delete this environment while hooks point at it. Installing or
uninstalling replaces Archivum hook entries from any Python path, so reinstalling
from the root also removes hooks installed from the former `v2/` directory. In Codex,
review and trust the newly installed hooks using `/hooks`; disabled hooks cannot
capture or inject. The agent process must inherit the environment variables,
including when launched from a desktop app. Restart the agent to load settings.
Use `uninstall` instead of `install` to remove these entries. The hook captures
supported Claude/Codex JSONL conversation records at Stop, and injects a bounded
brief at SessionStart. Codex's transcript format is explicitly unstable; missing,
malformed or unsupported transcripts are reported and require attention.

The default offline spool is `~/.local/share/archivum-v2/spool.sqlite`; override
with `ARCHIVUM_SPOOL`. Up to five queued chunks are retried per subsequent hook.
Each chunk is bound to the `ARCHIVUM_URL` it was captured under and is only sent
there; chunks queued with no URL set (or by older versions) go to the next
configured server.
Backlogs need further agent activity to drain; no separate background uploader
is installed. Hook failures do not intentionally block the session. Inspect
agent hook diagnostics and source status; a successful hook or queued source is
not proof that a fact was extracted.

## MCP

Run `uv run python -m archivum_v2.mcp_server` as a **stdio** MCP server with
`ARCHIVUM_URL` and `ARCHIVUM_TOKEN` set in its environment. Configure the client
to launch the v2 environment's Python with arguments `-m archivum_v2.mcp_server`.
The tools are `retain`, `recall`, `brief` and `correct` (see
[Recall, entities and summaries](#recall-entities-and-summaries) for their
options); `correct` requires an owner token and returns an authorization error with an agent token.

### Remote MCP with OAuth (for Instinct and other hosted agents)

Hosted agents that can only connect to OAuth MCP servers use the server's own
`/mcp` endpoint. Enable it by setting `ARCHIVUM_PUBLIC_URL` to the HTTPS address
those agents reach the server at (for example `https://archivum.example.com`),
then restart. The server then also serves OAuth discovery
(`/.well-known/oauth-protected-resource/mcp`,
`/.well-known/oauth-authorization-server`), dynamic client registration,
`/authorize`, `/token` and `/revoke`. Plain HTTP is only accepted for
`localhost`. Without `ARCHIVUM_PUBLIC_URL` none of these routes exist.

To connect an agent, give it `https://<your address>/mcp` as the MCP server URL.
It registers itself and opens Archivum's consent page, which names the agent and
the host it will return to. Paste your **owner token** there and approve. Check
that host before approving: anyone can register a client, and approval is what
grants access. Approval creates an agent client listed in the owner console as
`oauth: <agent name>`; revoking it there immediately ends that agent's access
and refresh tokens. Access tokens last an hour and refresh tokens 30 days; each
refresh token works once.

Remote agents get `retain`, `recall` and `brief`, with agent-level access: they
read every current fact and add sources, but cannot correct, delete, list raw
sources or manage clients, so `correct` is not offered. Sources they retain are
recorded with agent `mcp:oauth: <agent name>`.

## Generic ingestion and Instinct

An agent with an individual agent token may submit a text event over HTTPS or a
trusted private network:

```sh
curl -sS -X POST "$ARCHIVUM_URL/v1/ingest" \
  -H "Authorization: Bearer $ARCHIVUM_TOKEN" -H 'Content-Type: application/json' \
  -d '{"source":"instinct","event_id":"stable-event-123","text":"I learned a useful fact today."}'
```

`source` is a nonempty producer name (at most 90 characters); `event_id` is a
stable non-secret identifier (at most 500), unique per client and source; `text`
is nonempty and at most 1,000,000 characters. Include an event date in the text
when known. A `202` response has `id` and `status`; it means queued, not
extracted. Retrying identical content with the same identifiers returns the same
ID; different content returns `409`. `GET /v1/facts?q=...` and `GET /v1/brief`
provide read access. Never put secrets in source names or event IDs.

This is a generic adapter boundary. For Instinct, the intended path is the remote
MCP endpoint above, since Instinct can connect to OAuth MCP servers. The OAuth
flow is covered by automated tests with a simulated client; a real Instinct
connection has not been run yet.

## Company sharing switch-on checklist

Company capture is off by default. Before enabling it for the team, the owner
must complete these steps in order:

1. Get explicit team agreement for company fact capture and provider handling.
   Transcript search and vault export need separate later agreements.
2. Register the initial members with `POST /v1/company/users`.
3. Register at least two pilot projects with `POST /v1/company/projects`.
4. Register each approved checkout with `POST /v1/company/repo-mappings`, using
   the canonical `host/owner/repo` remote.
5. Issue company-scoped credentials only for approved agents and keep private
   credentials private-only.
6. Confirm `GET /v1/company/capture-pause` returns `false`; set it back to
   `true` to pause capture without changing hooks.
7. Set `ARCHIVUM_COMPANY_CAPTURE=1` only on approved company hook sessions, with
   `ARCHIVUM_SCOPE=company`, `ARCHIVUM_PROJECT_ID`, `ARCHIVUM_REPO_ID` and
   `ARCHIVUM_CLIENT_ID`.
8. Set `ARCHIVUM_COMPANY_PROVIDER_APPROVED=1` only after the model-provider
   handling is approved for company extraction and company query embeddings.
9. Verify with synthetic text first: company capture stores only company sources,
   private recall still sees private data, company recall does not, and revoked
   or wrong-scope clients get no access.

## Backup and tests

With `ARCHIVUM_DB` set as on the server, create a new, mode-`0600` consistent
SQLite backup without overwriting an existing file:

```sh
uv run python -m archivum_v2.backup /safe/path/brain-backup.sqlite
uv run --group dev python -m pytest -c pyproject.toml tests -q
```

Handle backups as sensitive data and test restoration independently.

For a private-only upgrade, rehearse on a restricted copy first. Copy the
database into a mode-`0700` directory, make a mode-`0600` pre-migration snapshot
inside that directory before starting upgraded code, run the upgraded code only
against the copy, and practice rollback from the snapshot. Verify row counts,
private recall parity, an empty company view, and the restored copy's
pre-migration schema.

Cutover:

1. Stop the old server before the final snapshot so no writes are missed.
2. Run the backup command against the stopped database and compare row counts
   with the live file before treating the snapshot as usable.
3. Start only the fully reviewed upgraded code. Do not deploy a lower stacked
   PR tip against the database.
4. Check private recall, row counts, existing bearer-token access, old-hook
   capture, and an empty company view. OAuth agents must be approved again.
5. Upgrade hooks only after the private hook-upgrade checks pass. Keep company
   capture and company writes disabled until the separate company-capture review
   items are complete.

Rollback:

1. Stop the upgraded server. Do not open the upgraded file with old code.
2. Move the upgraded database and any matching `-journal`, `-wal` and `-shm`
   sidecar files aside so private memories saved since cutover can be inspected.
   `restore_backup` prints the set-aside directory when it performs this move.
3. Restore the pre-migration snapshot into place with mode `0600`, start the old
   code and token configuration, then verify integrity and private recall.
4. Revoke again any credentials revoked after cutover; restoring the snapshot can
   restore their credential hashes.
5. Copy later private sources back from the set-aside upgraded database, then
   let the old server process them as pending sources:

   ```sh
   uv run python scripts/copy_private_sources_back.py /path/to/set-aside/brain.sqlite /path/to/restored/brain.sqlite
   ```

   Corrections made since cutover must be repeated manually.
