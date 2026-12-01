# Archivum v2 (development)

An independent, single-owner personal-memory service. It does not migrate or
modify v1. See the [specification](../docs/v2/2026-12-01-v2-spec.md) for the
target and the [post-mortem](../docs/v2/2026-11-30-v1-postmortem.md) for why.

## Current status and privacy

This is an early implementation, not a verified production deployment. Tests use
synthetic data and a fake extractor. On 2026-12-01, isolated smoke tests with
Claude Code 2.1.333 and Codex 0.171.0 both injected a seeded brief and uploaded
their transcripts; a second Claude session received a fact from the fake
extractor. Codex's temporary hook trust was bypassed for this controlled test.
Real provider extraction and installation on the target machines remain to be
checked. Instinct has no verified public custom MCP or API integration; this code
does not connect it.

The server stores source text and derived facts in SQLite. Its LLM extractor sends
captured conversation text and candidate facts to the configured provider. Hooks
capture conversation text, including potentially sensitive information, and keep
an offline queue on disk. Common credential shapes are filtered before spooling
and storage, but **redaction is not comprehensive** and does not remove general
personal data. Do not enable capture for sessions containing credentials or data
you are unwilling to send to your provider. Tool outputs and model thinking are
excluded, but secrets typed into ordinary messages can still be captured.

One shared bearer token grants full read, write, correction and deletion access;
it is not per-device. Keep the token, database, local spool and backups private.
The example binds to loopback. To access the server from another machine, use an
authenticated private network or TLS-terminating reverse proxy; never expose
plain HTTP to an untrusted network. Revoking access requires rotating the shared
token on the server and every client. No credentials belong in chat messages.

## Run the server

Requires Python 3.12+, `uv`, and an OpenAI-compatible chat-completions endpoint
that supports JSON-object responses. The endpoint, API key and model are
explicitly configured; no model or provider is silently selected.

```sh
cd v2
uv sync --locked --group dev
export ARCHIVUM_TOKEN="$(openssl rand -hex 32)"
export ARCHIVUM_LLM_BASE_URL="https://your-provider.example/v1"
export ARCHIVUM_LLM_API_KEY="your-provider-key"
export ARCHIVUM_LLM_MODEL="your-model"
uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port 8474
```

Set `ARCHIVUM_DB` to choose the database; the default is
`~/.local/share/archivum-v2/brain.sqlite`. The database is created with mode
`0600`. Open `http://127.0.0.1:8474/`, enter the server token, and browse current
facts, source status and history. Corrections preserve history; deleting a source
removes facts with no other supporting source. The token stays in the page's memory, not browser
storage. The service processes pending sources on a 30-second cycle; failures
remain visible and are retried. A `202` response means queued, not extracted.

## Link a coding agent

Install this package on each machine, set `ARCHIVUM_URL` and `ARCHIVUM_TOKEN` in
the environment that launches the agent, and run the corresponding command:

```sh
cd v2
uv sync --locked
export ARCHIVUM_URL="http://127.0.0.1:8474"
export ARCHIVUM_TOKEN="the-same-server-token"
uv run python -m archivum_v2.install install claude
uv run python -m archivum_v2.install install codex
```

Commands update only their own hook entries and preserve other JSON settings;
do not move or delete the v2 environment while hooks point at it. In Codex,
review and trust the newly installed hooks using `/hooks`; disabled hooks cannot
capture or inject. The agent process must inherit the environment variables,
including when launched from a desktop app. Restart the agent to load settings.
Use `uninstall` instead of `install` to remove these entries. The hook captures
supported Claude/Codex JSONL conversation records at Stop, and injects a bounded
brief at SessionStart. Codex's transcript format is explicitly unstable; missing,
malformed or unsupported transcripts are reported and require attention.

The default offline spool is `~/.local/share/archivum-v2/spool.sqlite`; override
with `ARCHIVUM_SPOOL`. Up to five queued chunks are retried per subsequent hook.
Backlogs need further agent activity to drain; no separate background uploader
is installed. Hook failures do not intentionally block the session. Inspect
agent hook diagnostics and source status; a successful hook or queued source is
not proof that a fact was extracted.

## MCP

Run `uv run python -m archivum_v2.mcp_server` as a **stdio** MCP server with
`ARCHIVUM_URL` and `ARCHIVUM_TOKEN` set in its environment. Configure the client
to launch the v2 environment's Python with arguments `-m archivum_v2.mcp_server`.
The tools are `retain`, `recall`, `brief` and `correct`. This is not a remote
HTTP MCP endpoint and is not evidence that Instinct can connect.

## Backup and tests

With `ARCHIVUM_DB` set as on the server, create a new, mode-`0600` consistent
SQLite backup without overwriting an existing file:

```sh
uv run python -m archivum_v2.backup /safe/path/brain-backup.sqlite
uv run --group dev python -m pytest -c pyproject.toml tests -q
```

To restore, stop the server and replace the database with a copy of the backup,
including appropriate file permissions; start the server and inspect the owner
console. Handle backups as sensitive data and test restoration independently.
