# Setting up the team vault

Steps for the owner. None of this has been done: there is no `hexera-brain`
repository, no sync credential has been issued, and the server has the vault
switched off. `tests/test_vault_setup.py` runs every command below as written, in
this order, against a throwaway home folder, server and Git remote.

Before starting, the four founders should agree on two things: that everything
committed to the vault is visible to all of them for good, and which embedding or
model providers may see company text. Pages themselves are never sent to a model.

You need company sharing deployed (the README's *Company sharing switch-on
checklist*), because it is what registers members and issues company credentials.
It can stay paused the whole time. Run the commands from an Archivum checkout.
`ARCHIVUM_URL` is the server's address and `OWNER_TOKEN` your private owner token.

## 1. Create the repository

`ORG` is your GitHub organisation.

```sh
cp -R vault-template ~/hexera-brain
git -C ~/hexera-brain init -b main
git -C ~/hexera-brain add -A
git -C ~/hexera-brain commit -m "Start the team vault"
gh repo create "$ORG/hexera-brain" --private --source ~/hexera-brain --push
```

Then invite the other three founders under the repository's Settings, Collaborators.
Check that it says **Private** first.

If you want another name, change `namespace` in `.archivum-vault.json` and use that
name below. The sync refuses to run when the two differ.

## 2. Open it in Obsidian

Everyone clones the repository and uses *Open folder as vault*, then turns on
Settings, Core plugins, **Templates**. The template folder is already set. Commit
and push with Git as usual; no Obsidian plugin is needed.

## 3. Turn it on

Restart the server with company sharing and the team vault on. In a service file, set
the same two variables there instead.

```sh
export ARCHIVUM_COMPANY_CAPTURE=1
export ARCHIVUM_VAULT_AUDIENCES=company
uv run uvicorn archivum_v2.api:create_default_app --factory --host 127.0.0.1 --port "${ARCHIVUM_PORT:-8474}"
```

`company` turns on the team vault only. Use `private,company` if you also want your
personal one; `private` alone leaves the team vault off.

## 4. Register the member and issue the sync credential

Synced pages are recorded under a member, so register one first. Skip this if the
company checklist already did it. Use a person's own handle, not the built-in `owner`.

```sh
company() { curl -fsS -H "Authorization: Bearer $OWNER_TOKEN" -H 'Content-Type: application/json' "$@"; }
company -X POST "$ARCHIVUM_URL/v1/company/users" -d '{"handle":"alice","display_name":"Alice"}'
```

Then on the server, with `ARCHIVUM_DB` set as for the service:

```sh
uv run python -m archivum_v2.vault company hexera-brain --user alice
```

The token is printed once. It can sync this one vault and do nothing else: it cannot
read memory or another vault. A name stays in the audience it was first issued for,
so check the word `company` before pressing return. A refused command, such as one
naming an unknown member, reserves nothing.

## 5. Sync

On one machine. `SYNC_TOKEN` is the token from step 4.

```sh
ARCHIVUM_TOKEN="$SYNC_TOKEN" uv run python scripts/sync_vault.py --url "$ARCHIVUM_URL" --repo ~/hexera-brain --dry-run
ARCHIVUM_TOKEN="$SYNC_TOKEN" uv run python scripts/sync_vault.py --url "$ARCHIVUM_URL" --repo ~/hexera-brain
```

Only committed pages are sent. Run it again after each pull, by hand or from a
scheduled job. If it runs in CI, fetch the full history (`fetch-depth: 0`), because
the script checks that the checkout is not older than what the server has.

- **Limits:** 5,000 changed pages and 5,000 deleted ones in one sync, and 200,000
  characters in a page. Bring in a larger vault over several commits: check out and
  sync an earlier commit first.
- **Held back:** a page that looks like it holds a credential, in its text or its file
  name, or whose name or text is not UTF-8, is reported and not sent. The rest is.
- **Altered:** where something may be a secret but probably is not, such as the value
  after `password:`, it is replaced with `[REDACTED]` and the page is reported.
- **This is a safety net, not a guarantee.** It misses secrets that nothing marks as one,
  such as a password alone on its line. Never put secrets in a vault. If one gets in,
  replace the secret itself, because Git keeps the old text.
- **Exit code 1** means nothing was synced, or that some pages were held back; the
  output says which.

## 6. Let agents read pages

No agent can read pages until you allow it, one agent at a time. Issue a company
credential for a member's agent. Never use `POST /v1/clients` here: it issues tokens
for your private memory.

```sh
company -X POST "$ARCHIVUM_URL/v1/company/clients" -d '{"label":"alice laptop","user":"alice"}'; echo
```

`CLIENT_ID` is the `id` in the answer and `COMPANY_TOKEN` its `token`, shown only once.

```sh
company -X POST "$ARCHIVUM_URL/v1/company/clients/$CLIENT_ID/permissions" -d '{"permission":"pages","granted":true}'
curl -fsS -H "Authorization: Bearer $COMPANY_TOKEN" "$ARCHIVUM_URL/v1/pages?q=project"
```

Matching pages come back with their Git revision; an empty list means no page has that
word. From then on the agent's `recall` includes pages too. A private agent never sees them.

## 7. Export summaries and open problems

This needs a company agent's token that may read problem and fix records (the
`sessions` permission), not the sync token. Issue one just for this:

```sh
company -X POST "$ARCHIVUM_URL/v1/company/clients" -d '{"label":"vault export","user":"alice"}'; echo
```

`EXPORT_ID` and `EXPORT_TOKEN` are the `id` and `token` in that answer.

```sh
company -X POST "$ARCHIVUM_URL/v1/company/clients/$EXPORT_ID/permissions" -d '{"permission":"sessions","granted":true}'
ARCHIVUM_TOKEN="$EXPORT_TOKEN" uv run python scripts/export_vault.py --url "$ARCHIVUM_URL" --repo ~/hexera-brain
git -C ~/hexera-brain add -N _generated
git -C ~/hexera-brain diff
```

Read the changes, then commit them yourself. The sync ignores `_generated/`, so they
are never read back.

```sh
git -C ~/hexera-brain add _generated
git -C ~/hexera-brain commit -m "Update generated summaries"
git -C ~/hexera-brain push
```

- **Open problems** come from the problem and fix records, which share session search's
  setting. If `ARCHIVUM_SEARCH_AUDIENCES` does not include `company`, there is no
  open-problems file, and an export removes the one from an earlier export.
- **What you commit stays.** A fact that is later corrected or deleted leaves the next
  export, but the old text stays in Git history and in everyone's clones.
- **Your edits are safe.** If a file the export would replace has uncommitted changes, or
  was not written by Archivum, it writes nothing and names the files.
- It refuses a checkout that is not a company vault on this server.

## A personal vault

The same tools work for private notes, in a **separate** repository with its own
`namespace` and a private credential:

```sh
uv run python -m archivum_v2.vault private:owner owner-notes
```

Turn it on with `ARCHIVUM_VAULT_AUDIENCES=private,company`, or `private` without the team
vault. Allow each of your agents under Agents in the owner console, where *Allow pages*
is separate from *Allow sessions*. A hosted agent can also be allowed on its approval page.

## Undoing things

See who has access, then stop one of them. `CLIENT_ID` is an `id` from the list; the
sync credential is there as `vault sync: hexera-brain`. Both commands also work with
company sharing off.

```sh
company "$ARCHIVUM_URL/v1/company/clients"; echo
company -X POST "$ARCHIVUM_URL/v1/company/clients/$CLIENT_ID/permissions" -d '{"permission":"pages","granted":false}'
company -X POST "$ARCHIVUM_URL/v1/company/clients/$CLIENT_ID/revoke"
```

- **Remove a page**: delete it in Git and sync. It leaves search at once and its text is
  overwritten in the database file, but it stays in Git history, in everyone's clones and in
  earlier database backups.
- **Stop syncing**: revoke the sync credential. Its pages stay searchable.
- **Hide the team's pages**: take `company` out of `ARCHIVUM_VAULT_AUDIENCES` and restart. Turning it back on restores them.
- **A leaked password or token**: change it first. Removing the page does not undo the leak.
