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
facts, source status and history. The console has a page per entity with its summary and dated facts, search with date and entity filters (⌘K jumps anywhere), sources with their extraction status, fact history, and the agents that hold tokens, which you can revoke. Corrections preserve history. A new fact replaces an older one, also under another topic, only when it is certainly the later one and the model, asked again about just those two facts, says why; otherwise both stay. A fact's Versions show that reason, and **Both are true: undo** (`POST /v1/facts/<id>/undo-replacement`) makes the older fact current again, and it is never replaced automatically after that. Deleting a source
removes facts with no other supporting source. Opened this way, the token stays in the page's
memory, not browser storage; to stay signed in, see
[Signing in with a passkey](#signing-in-with-a-passkey). The service processes pending sources on a 30-second cycle. Long
sources are extracted in pieces of up to 10,000 characters, saving progress after each,
while the stored source stays whole. Failures remain visible and are retried: once
on the next cycle, then after waits that double up to an hour. An unreachable provider
is retried every cycle. A text that times out goes on in pieces half as long, down to
2,500 characters. If it still times out after 20 failures in a row (about 13 hours), the
service stops trying, unless the model answers no other text either: the text stays stored
and is shown as failed with "extraction stopped". A `202` response means queued, not extracted.

Private sessions with typed messages are read first, in the order they arrived, except that up to five waiting
texts of one chat are read in a row. Turns that another agent or a
background task started come after them, and turns that an automatic Archductor watch notice started last. Once
one of those others has waited two hours, every third turn goes to them although typed ones are waiting, and
of these turns every sixth to an automatic one that has waited that long. That is a share of the turns, not a
limit on the wait: while more arrives than can be read, automatic turns can wait for many hours. None is ever
skipped. Only messages that `archivum_v2/automatic.py` recognises as a whole count as automatic or from agents;
anything else, notes and company sources count as typed. A message typed while such a turn is running does not count
when the hooks did not record it.
`GET /v1/sources/waiting` tells the owner how many texts of each kind wait and when the oldest arrived, so a growing
backlog of automatic turns is noticed.

Texts of one chat that are read in the same round share a list of known facts: it stays as it was for the text before,
without facts that were replaced or deleted since, and facts that are new to it are added at the end. The model server
then has less to work out again. Above 60 facts the list starts afresh with the 40 closest to the text.

A long source does not hold up others of its kind: before each further piece up to five turns go to other
waiting sources, also to ones that have arrived since. All long sources of a kind share these turns, and each is
read to its end. A round of reading takes in what arrives meanwhile and ends after about an hour; then failed
sources that are due, embeddings and summaries have their turn. Sources that failed 19 times in a row come last, so
while more than an hour of other work waits they are not tried again; they stay stored.

In private memory "newest first" follows when a fact was said, not when it was read, so an older turn
read late does not come before newer facts, and it never replaces one. When such a text says something
that a newer fact may have made out of date (one on the same topic, or one the model itself took it to replace),
the model is asked about the two, and only a
clear yes stores the older fact as already replaced; it can be undone like any other replacement. If that newer fact
has replaced others which were also certainly said later, the model is asked about the earliest of these instead, and
the older fact takes its place below it. A fact that the owner corrected is never used for this.

The model also sees known facts, and sometimes fills a new one up with details of another. A private fact with a number,
or two rare words, that its text does not have but one known fact does, is stored and marked in the table `put_together`.
The mark belongs to the fact and that text, also when the text only repeats a known fact. A fact that no text states itself
hides nothing: it replaces no other, and nothing is stored as replaced by it.

Extraction requests use a temperature of 0.2 unless `ARCHIVUM_LLM_EXTRA_BODY` sets another.

`ARCHIVUM_MANAGERS` is optional: names, separated by commas, of managing agents that open their messages
with "From <name>". Rules in such messages are stored as theirs, not as the owner's.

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

### Signing in with a passkey

With `ARCHIVUM_PUBLIC_URL` set (see [Remote MCP with OAuth](#remote-mcp-with-oauth-for-instinct-and-other-hosted-agents)),
the console at that address signs you in with Face ID, Touch ID or another passkey:

1. Once, on any device: open the address, paste the owner token and choose **Add Face ID or Touch ID**.
   A passkey saved in iCloud Keychain also works on your other Apple devices.
2. From then on: **Sign in with Face ID or Touch ID**. The browser stays signed in until it has not
   been used for 30 days, or for 180 days in total.
3. A device without the passkey: on a signed-in browser open **Devices**, then **Sign in another
   device**, and scan the code. It works once, for 3 minutes. The new device can then add its own passkey.

**Devices** lists every signed-in browser and passkey. You can sign out one or all others, and removing a
passkey signs out every browser it opened. A browser let in by a one-time link depends on the same passkey or
owner token as the browser that made the link, so it is signed out with it. If all passkeys are lost, sign in with
the owner token.

If the owner token may have leaked, choose **Replace** next to it under **Agents**. You get a new token first; then
the old one is revoked and, unless you untick it, all passkeys are removed and every browser is signed out, because
whoever had the token could have added a passkey. Then check the agents list for tokens you do not know. The API does
the same: `POST /v1/clients/{id}/revoke` on a private owner token clears all logins unless you add `?keep_logins=true`.

Adding or removing a passkey, making a link, issuing a token, letting an agent read sessions, revoking an owner token and deleting a source
ask for the passkey or owner token again if the last check is over 5 minutes old. Approving an OAuth agent
always asks, for that one request; being signed in is not enough.
The same check applies to everything that widens company sharing: adding a member, project, repository or
company token, and ending a pause. Withdrawing any of them never needs it.

The cookie is `HttpOnly`, `Secure` and `SameSite=Strict`, and only a hash of it is stored. Changes made with it
must come from the `ARCHIVUM_PUBLIC_URL` origin; `Host` and forwarded headers are not trusted for this. After
ten wrong owner tokens or links from one address within 5 minutes, further wrong ones get `429`. The right token,
link or passkey always works, so nobody can lock you out by guessing. The addresses are only right with
`FORWARDED_ALLOW_IPS` set as in the [Cutover](#backup-and-tests) steps.

The console and the approval page run only their own scripts. Their policy names each one by its hash, so a script added
on the way, such as Cloudflare's analytics, is blocked.

Changing the public host name makes existing passkeys unusable: sign in with the owner token and add new ones.
Passkeys (public keys only), session hashes and link hashes are in the tables `web_passkeys`, `web_sessions` and
`web_links`. They are created when missing and do not change the schema version, like the OAuth tables. Any later
change to these three tables needs a numbered migration.

#### If the owner token and all passkeys are lost

On the server, with `ARCHIVUM_DB` set as for the server, which does not need to be stopped:

```sh
uv run python -m archivum_v2.bootstrap --replace-owner
```

In one step this revokes all of the owner's tokens, signs every browser out, removes every passkey and prints a new
owner token **once**. Agent tokens keep working: sign in with the new token, then revoke any you do not know under
**Agents**.

#### Signing out from the server

**Sign out everywhere** on the Devices page ends every session, including your own. The same from the server, with
`ARCHIVUM_DB` set as for the server, which does not need to be stopped:

```sh
uv run python -m archivum_v2.sign_out              # every browser
uv run python -m archivum_v2.sign_out --passkeys   # and remove every passkey
```

A snapshot can hold devices and passkeys you have removed since. `restore_backup` clears them from the restored
copy; if you copy a snapshot into place yourself, or restore it with a version of `restore_backup` from before passkeys,
run the command with `--passkeys` afterwards (see [Rollback](#backup-and-tests)).
Rolling back only the code leaves the tables unused in the database, and nobody can sign a device out meanwhile, so
clear the sessions then too.

### The map

**Map** in the console draws the people, projects, machines, services, tools and organizations in your private memory
and how they connect. It opens with the biggest ones around you. Tap one to put it in the middle with its strongest
neighbours, and read its summary, current facts, their sources and earlier versions. **Show more** adds the next ones;
**7, 30 or 90 days** keeps to what was learned lately; the search box finds things and facts.

A line means one of two things, and **Why?** or tapping the line shows which: current facts about both came from the same
source, or a current fact about one names the other. One mention counts for a quarter of a source that is about just those
two things. In a period, only what was learned in it counts, for lines as well. Lines that do not touch the thing in the
middle are paler. Dotted lines lead to topics that several things share, such as `deployment`.

A missing line is better than a wrong one, so names in text are matched strictly:

- The longest name wins: "perceo-control" is not a mention of `perceo`, and neither is "perceo-studio" or "perceo.example".
- A name made only of ordinary words, such as `will`, `docker`, `jordan` or `next-step`, is never matched in text, however it is
  written. Such a thing is linked by a shared source, or by a fact filed under it with its kind (`project:site:tool:slack`).
- A name that two things share links to neither of them, because the text does not say which one is meant.

The ordinary words are in `archivum_v2/ordinary_words.txt`, nearly all taken from [SCOWL](http://wordlist.aspell.net),
whose licence is at the top of the file. Nothing is stored for the map and no model is asked. The server works it out when it is first
opened and reuses it until facts or names change. Only the private owner can open it.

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
them at once. Step 11 of the [checklist](#company-sharing-switch-on-checklist) has the commands.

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
Company sessions are stricter: only the messages of a shared turn become searchable, never tool
errors, and the server ignores any branch and refuses search text that differs from the turn's text.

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

### Vault pages (off by default)

`ARCHIVUM_VAULT_AUDIENCES` turns vault pages on for `private`, `company` or both
(`private,company`). Unset, nobody has them, and naming one never turns on the other.
The server then also holds markdown pages from a Git repository edited in Obsidian. `scripts/sync_vault.py` sends the pages committed at
HEAD: edits replace every old section, renames move, and deleted pages leave the
index. Pages are redacted and indexed by heading, and never sent to a model.

- **Whose pages they are** depends only on the sync credential and its namespace,
  which belongs to one audience permanently. Nothing written in a page changes it.
- **Reading needs the owner's approval for each token**, separately from sessions: the
  `pages` permission, given the same way. Every agent, existing or new, starts without it,
  and an agent without it gets the answers it got before. For a company agent, use
  `POST /v1/company/clients/{id}/permissions`. From a signed-in browser, granting it asks
  you to confirm it's you if you have not done so recently; withdrawing it never does.
- **Redaction** covers more credential shapes than captures and leaves ordinary code such as
  `max_retries = 5` alone. A sync names each page it altered or held back.
- `GET /v1/pages?q=...&project=...` returns matching sections with the page's path,
  project, links, Git revision and Git's author name (a label, not verified). The MCP
  `recall` tools add up to five as `pages`, unless `since`, `until` or `entity` is given.
- Where session search is also on for the same audience, the MCP `search` tools add pages
  the same way, beside the hits and without changing them. `project` narrows both;
  `author`, `since` and `until` leave pages out.
- `scripts/export_vault.py` writes company summaries (lists of current company facts by
  project) and open problems into the vault's `_generated/` folder for you to review
  and commit. It needs a company token with the `sessions` permission, writes nothing if a
  file has uncommitted edits, and that folder is never imported.

`vault-template/` is a ready-made vault, and
[docs/v2/vault-setup.md](docs/v2/vault-setup.md) has the setup steps. For your own private notes, use
`vault-template-personal/` and [docs/v2/personal-vault-setup.md](docs/v2/personal-vault-setup.md).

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
owner remains, an operator with local database access can run bootstrap again; to replace a lost one, see
[If the owner token and all passkeys are lost](#if-the-owner-token-and-all-passkeys-are-lost).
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

Install this package on each machine and run the command for its agent, with the
server address and that agent's token set in the shell:

```sh
uv sync --locked
export ARCHIVUM_URL="http://127.0.0.1:8474"
export ARCHIVUM_TOKEN="the-individual-agent-token"
uv run python -m archivum_v2.install install claude
uv run python -m archivum_v2.install install codex   # with the Codex token
```

The first time, the installer saves the address and token in
`~/.local/share/archivum-v2/<agent>.env` (mode `0600`) and points the hooks at
`~/.local/share/archivum-v2/bin/python-<agent>`, a small launcher that loads them, so
the hooks work however the agent is started. It always runs the installed version, also when the
agent works in an Archivum checkout. Running it again keeps what is saved and
needs nothing set; to change the address or token, edit that file. It installs nothing if
it has neither, and it keeps a launcher of your own if that supplies both. A session that
sets both variables itself uses its own.

Every install ends with a check. From an empty folder outside any checkout, it runs the exact hook
commands from the agent's settings file, and the MCP adapter as the agent has it registered (or as
it would run from this version). It also compares the code the hooks run with the installer's own, so
a launcher that still points at an older version is not taken for an upgrade. It uses an empty
transcript and a throwaway spool, so it sends nothing and leaves waiting conversations alone. The last
line says what was checked: an adapter registered in another way, for example through `uv run`, is not
started, and one that runs another version is only mentioned.

If the check fails, or the installer is interrupted, it puts back the previous hooks, launcher and
saved settings and says why. A setting the agent saved in the meantime stays. For that to bring back
the previous version, install each version in its own folder and keep the last one.

Commands update only their own hook entries and preserve other JSON settings;
do not move or delete this environment while hooks point at it. Installing or
uninstalling replaces Archivum hook entries from any Python path, so reinstalling
from the root also removes hooks installed from the former `v2/` directory. In Codex,
review and trust the newly installed hooks using `/hooks`; disabled hooks cannot
capture or inject. Restart the agent to load settings.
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
is installed. Hook failures do not intentionally block the session.

If captures only pile up, the agent shows a warning with their number and the reason. A
missing address or token, or a refusal by the server, is shown at once; an unreachable or
failing server, or captures saved for another address, after an hour. It appears at each
session start and at most once an hour otherwise. Paused sessions show nothing. Inspect
agent hook diagnostics and source status; a successful hook or queued source is
not proof that a fact was extracted.

From a transcript record over 1 MB only the text is captured: images and other encoded data are
removed, and a record over 64 MB is passed. A complete record that cannot be read is passed too, and noted
without its text in the hook's error output; a last line that is still being written is waited for. A long
backlog is taken in short steps within the hook's time; the next Stop goes on from there. A paused Stop passes
everything written so far, and none of that is sent later. The agent shows a warning if a session's position has
not moved since the previous Stop although there is more to read, if its transcript became shorter, if the
spool cannot be written, or if the hook fails unexpectedly.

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
the host it will return to, and warns when either has characters that can imitate others. Approve with your **passkey** or **owner token**. Check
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

Company sharing is off by default. Do these steps in order. `tests/test_company_checklist.py`
runs every command below as written, against a local server and a fake provider.

What gets shared: facts extracted from whole turns that ran in an approved checkout. A turn is
uploaded only if the hook recorded it as company when its prompt was sent and every check still
passes when the agent stops. Anything else is dropped for good, never sent later. In particular:

- The first turn of each new session is not shared.
- Only what the person typed and the agent answered is shared, not text the agent or the editor adds,
  such as instruction files, reminders, open files and selections. If it is not certain where such text
  ends, the turn is skipped. A message typed while the agent is working
  starts a new turn, and the part before it is dropped.
- A pause, another repository, a private-mode turn, a message the person did not type (from another
  agent session, a channel or a finished background task), or a rewritten or forked transcript ends
  sharing for that session. So does a server restart or any change to members or mappings that
  withdraws access. Start a new session to share again.
- During the pilot, use Codex from the terminal only. Its editor extension mixes the selection into
  the typed message, so those turns are skipped, and this was not checked in a real editor session.
- This was checked with real sessions of Claude Code 2.1.358, in the terminal and in its VS Code
  extension, and of Codex 0.155.1 in the terminal. Other editors were not checked. If another version
  writes its transcripts differently, its turns are skipped; check step 8 again after an upgrade.
- If the agent opens a personal file or uses a private tool during a company turn, what it says
  about it is company text. Do personal work in a separate session.

1. Get explicit agreement from every member to share extracted facts, and to how the model
   provider handles company text. Transcript search and vault export need separate agreements.

2. Upgrade the server, then restart it with company sharing on. Pause capture before anything
   else. `OWNER_TOKEN` is your private owner token and `ARCHIVUM_URL` the server's address.

   ```sh
   export ARCHIVUM_COMPANY_CAPTURE=1
   uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port "${ARCHIVUM_PORT:-8474}"
   ```

   ```sh
   company() { curl -fsS -H "Authorization: Bearer $OWNER_TOKEN" -H 'Content-Type: application/json' "$@"; }
   company -X POST "$ARCHIVUM_URL/v1/company/capture-pause" -d '{"paused":true}'
   ```

3. Add each member under their own handle, including yourself. Do not use the built-in `owner`.

   ```sh
   company -X POST "$ARCHIVUM_URL/v1/company/users" -d '{"handle":"alice","display_name":"Alice"}'
   company -X POST "$ARCHIVUM_URL/v1/company/users" -d '{"handle":"bob","display_name":"Bob"}'
   ```

4. Add the pilot projects, then map each approved repository to its project. Use the full
   `host/owner/repo` of the `origin` remote.

   ```sh
   company -X POST "$ARCHIVUM_URL/v1/company/projects" -d '{"slug":"project-a","label":"Project A"}'
   company -X POST "$ARCHIVUM_URL/v1/company/projects" -d '{"slug":"project-b","label":"Project B"}'
   company -X POST "$ARCHIVUM_URL/v1/company/repo-mappings" -d '{"repo":"github.com/hexera/project-a","project":"project-a"}'
   company -X POST "$ARCHIVUM_URL/v1/company/repo-mappings" -d '{"repo":"github.com/hexera/project-b","project":"project-b"}'
   company "$ARCHIVUM_URL/v1/company/repo-mappings"
   ```

5. Issue one company credential for each member's device. Each response has an `id` and a token
   shown only once; pass the token on privately. Never use `POST /v1/clients` here: it issues
   tokens for your private memory.

   ```sh
   company -X POST "$ARCHIVUM_URL/v1/company/clients" -d '{"label":"alice laptop","user":"alice"}'; echo
   company -X POST "$ARCHIVUM_URL/v1/company/clients" -d '{"label":"bob laptop","user":"bob"}'; echo
   company "$ARCHIVUM_URL/v1/company/clients"
   ```

6. On every member's machine, upgrade this package and reinstall the hooks with `--company`,
   which adds the turn-start hook. Use `install codex --company` for Codex. The server refuses
   company text from older hooks.

   ```sh
   uv sync --locked
   uv run python -m archivum_v2.install install claude --company
   ```

   This never saves the company token. On a machine without private memory, the hooks handle only
   sessions started with the settings of step 7 and leave all others alone.

7. Only in the environment that launches a company session, set these. `COMPANY_TOKEN` is that
   member's token from step 5, and `ARCHIVUM_REPO_ID` the repository they are working in. The
   project comes from the mapping. Other sessions keep their private settings.

   ```sh
   export ARCHIVUM_URL ARCHIVUM_TOKEN="$COMPANY_TOKEN"
   export ARCHIVUM_SCOPE=company
   export ARCHIVUM_COMPANY_CAPTURE=1
   export ARCHIVUM_REPO_ID="github.com/hexera/project-a"
   ```

   To pause sharing on one machine, launch the agent with `ARCHIVUM_OFF=1`.

   Tell members not to change `ARCHIVUM_SPOOL`. All agents and modes on a machine must use the same
   one: otherwise a private turn inside a company session can go unnoticed, and later company
   answers could repeat what was said in it.

8. Unpause, then use synthetic text to check capture. Start a new session in the approved
   checkout and send two prompts; the second is shared. Sessions used during the pause stay
   unshared.

   ```sh
   company -X POST "$ARCHIVUM_URL/v1/company/capture-pause" -d '{"paused":false}'
   ```

9. Company text now waits on the server; none has reached the model provider. Once its handling
   is approved for company extraction and search, restart the server with approval on.

   ```sh
   export ARCHIVUM_COMPANY_CAPTURE=1
   export ARCHIVUM_COMPANY_PROVIDER_APPROVED=1
   uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port "${ARCHIVUM_PORT:-8474}"
   ```

10. Check that a member finds the synthetic fact, that your private recall does not show it, and
    that company recall shows nothing private.

    ```sh
    curl -fsS -H "Authorization: Bearer $COMPANY_TOKEN" "$ARCHIVUM_URL/v1/facts?q=retry"
    ```

11. Optional: company search, where members can search each other's shared turns word for word. Skip
    this step unless members agreed to it separately. On the server, with `ARCHIVUM_DB` set as for
    the server, record each member's agreement. Only what they say from then on becomes searchable.

    ```sh
    uv run python -m archivum_v2.search_agreement agree alice
    uv run python -m archivum_v2.search_agreement agree bob
    uv run python -m archivum_v2.search_agreement list
    ```

    Restart the server with company search on. If your private memory already uses search, write
    `private,company`. The restart ends sharing in open sessions, so start new ones.

    ```sh
    export ARCHIVUM_COMPANY_CAPTURE=1
    export ARCHIVUM_COMPANY_PROVIDER_APPROVED=1
    export ARCHIVUM_SEARCH_AUDIENCES=company
    uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port "${ARCHIVUM_PORT:-8474}"
    ```

    Add this to the settings of step 7 on each member's machine:

    ```sh
    export ARCHIVUM_SESSION_SEARCH=1
    ```

    Share a synthetic turn as in step 8. Then let each agent that may search do so (`CLIENT_ID` is
    its `id` from step 5), and check that it finds the turn.

    ```sh
    company -X POST "$ARCHIVUM_URL/v1/company/clients/$CLIENT_ID/permissions" -d '{"permission":"sessions","granted":true}'
    curl -fsS -H "Authorization: Bearer $COMPANY_TOKEN" "$ARCHIVUM_URL/v1/search?q=synthetic"
    ```

To withdraw a member's agreement to company search, run this on the server. It hides their sessions
from search at once, and agreeing again later does not bring them back. The hidden messages stay in
the database, and facts are not affected.

```sh
uv run python -m archivum_v2.search_agreement withdraw alice
```

To withdraw access, revoke a device (`CLIENT_ID` is the `id` from step 5), disable a member or
remove a repository. Each takes effect at once and drops turns in progress. Listing, revoking and
removing mappings also work with company sharing off.

```sh
company -X POST "$ARCHIVUM_URL/v1/company/clients/$CLIENT_ID/revoke"
company -X POST "$ARCHIVUM_URL/v1/company/users" -d '{"handle":"bob","display_name":"Bob","state":"disabled"}'
company -X DELETE "$ARCHIVUM_URL/v1/company/repo-mappings?repo=github.com/hexera/project-a"
```

To stop everyone, pause capture. This also blocks company corrections. Text from turns that
overlap the pause is dropped, not delayed.

```sh
company -X POST "$ARCHIVUM_URL/v1/company/capture-pause" -d '{"paused":true}'
```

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
3. If the TLS proxy or tunnel runs on another machine, set `FORWARDED_ALLOW_IPS` in the server's environment to
   that machine's address, for example `FORWARDED_ALLOW_IPS=192.0.2.10`, so that wrong sign-in attempts are counted per
   visitor. Never use `*`: anyone who can reach the server could then claim any address. After starting, open the console
   from a phone on mobile data and check that the access log shows the phone's address, not the tunnel's.
4. Start only the fully reviewed upgraded code. Do not deploy a lower stacked
   PR tip against the database.
5. Check private recall, row counts, existing bearer-token access, old-hook
   capture, and an empty company view. OAuth agents must be approved again.
6. Upgrade hooks only after the private hook-upgrade checks pass. Keep company
   capture and company writes disabled until the separate company-capture review
   items are complete.

Rollback:

1. Stop the upgraded server. Do not open the upgraded file with old code. Then clear the console's sessions, so
   no device signed in now is let back in by a later upgrade: `uv run python -m archivum_v2.sign_out`.
2. Move the upgraded database and any matching `-journal`, `-wal` and `-shm`
   sidecar files aside so private memories saved since cutover can be inspected.
   `restore_backup` prints the set-aside directory when it performs this move.
3. Restore the pre-migration snapshot into place with mode `0600`. If you copied it by hand, or
   used a `restore_backup` from before passkeys, run `uv run python -m archivum_v2.sign_out --passkeys` with the new code on it, or a device or
   passkey removed since the snapshot could come back. Start the old code and token configuration, then verify
   integrity and private recall.
4. Revoke again any credentials revoked after cutover; restoring the snapshot can
   restore their credential hashes.
5. Copy later private sources back from the set-aside upgraded database, then
   let the old server process them as pending sources:

   ```sh
   uv run python scripts/copy_private_sources_back.py /path/to/set-aside/brain.sqlite /path/to/restored/brain.sqlite
   ```

   Corrections made since cutover must be repeated manually.
