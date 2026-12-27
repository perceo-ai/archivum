# Setting up the team vault

Steps for the owner. None of this has been done: there is no `hexera-brain`
repository, no sync credential has been issued, and the server has the vault
switched off.

Before starting, the four founders should agree on two things: that everything
committed to the vault is visible to all of them for good, and which embedding or
model providers may see company text. Pages themselves are never sent to a model.

## 1. Create the repository

```sh
cp -R vault-template ~/hexera-brain
cd ~/hexera-brain
git init -b main && git add -A && git commit -m "Start the team vault"
gh repo create <org>/hexera-brain --private --source . --push
```

Then invite the other three founders under the repository's Settings, Collaborators.
Check that it says **Private** first.

If you want another name, change `namespace` in `.archivum-vault.json` and use that
name in step 3. The sync refuses to run when the two differ.

## 2. Open it in Obsidian

Everyone clones the repository and uses *Open folder as vault*, then turns on
Settings, Core plugins, **Templates**. The template folder is already set. Commit
and push with Git as usual; no Obsidian plugin is needed.

## 3. Issue the sync credential

On the server, with `ARCHIVUM_DB` set as for the service and the vault release
deployed:

```sh
uv run python -m archivum_v2.vault company hexera-brain --user <member>
```

The token is printed once. It can sync this one vault and do nothing else: it cannot
read memory or another vault. `<member>` must be an active member; synced pages are
recorded under them. A namespace stays in the audience it was first issued for, so
check the word `company` before pressing return.

## 4. Turn it on

Set `ARCHIVUM_VAULT_AUDIENCES=company` in the service's environment and restart it.
This turns on the team vault only. Use `private,company` if you also want your
personal one; `private` alone leaves the team vault off.

## 5. Sync

From an Archivum checkout, on one machine:

```sh
export ARCHIVUM_URL="https://<server>"
export ARCHIVUM_TOKEN="<sync token>"
uv run python scripts/sync_vault.py --repo ~/hexera-brain --dry-run
uv run python scripts/sync_vault.py --repo ~/hexera-brain
```

Only committed pages are sent. Run it again after each pull, by hand or from a
scheduled job. If it runs in CI, fetch the full history (`fetch-depth: 0`), because
the script checks that the checkout is not older than what the server has. An exit
code of 1 means nothing was synced, or that some pages were held back; the output
says which.

To check it, search for a phrase from a page with a company agent's `recall`. The
page should come back with its Git revision. Then search with a private agent; it
should not.

## 6. Export summaries and open problems

This uses an ordinary company reader's token, not the sync token:

```sh
ARCHIVUM_TOKEN="<company reader token>" uv run python scripts/export_vault.py --repo ~/hexera-brain
git -C ~/hexera-brain diff
```

New files are not shown by `git diff`, so check `git status` too. Read the changes,
then commit them yourself. The sync ignores `_generated/`, so they are never read back.

## A personal vault

The same tools work for private notes, in a **separate** repository with its own
`namespace` and a private credential:

```sh
uv run python -m archivum_v2.vault private:owner owner-notes
```

Turn it on with `ARCHIVUM_VAULT_AUDIENCES=private`.

## Undoing things

- **Remove a page**: delete it in Git and sync. It leaves search at once, but stays in
  Git history and in everyone's clones.
- **Stop syncing**: revoke the client named `vault sync: hexera-brain`. Its pages stay searchable.
- **Hide the team's pages**: take `company` out of `ARCHIVUM_VAULT_AUDIENCES` and restart. Turning it back on restores them.
- **A leaked password or token**: change it first. Removing the page does not undo the leak.
