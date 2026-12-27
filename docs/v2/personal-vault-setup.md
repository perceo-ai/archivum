# Setting up a personal vault

Private notes in Obsidian, kept in a private GitHub repository and searchable in Archivum
by you alone. `tests/test_personal_vault_setup.py` runs every `sh` command below as
written, in this order, against a throwaway server and Git remote.

The company vault is separate and stays off: see [vault-setup.md](vault-setup.md).

## 1. Create the repository

On your computer, from an Archivum checkout. Keep the vault out of iCloud and other
synced folders, which fight with Git.

```sh
mkdir -p ~/Vaults
cp -R vault-template-personal ~/Vaults/second-brain
git -C ~/Vaults/second-brain init -b main
git -C ~/Vaults/second-brain add -A
git -C ~/Vaults/second-brain commit -m "Start the vault"
gh repo create "$GITHUB_USER/second-brain" --private --source ~/Vaults/second-brain --push
```

Check that GitHub shows it as **Private**. For another name, change `namespace` in
`.archivum-vault.json` and use that name everywhere below.

## 2. Save automatically

- **Computer**: open the folder in Obsidian and install the community plugin **Git** (by
  Vinzent). Set it to commit and sync a few minutes after the last edit, and to pull on startup.
  Plugins stay out of the repository, so the phone does not get this one, which is unstable there.
- **iPhone**: in Obsidian, create an empty vault called `second-brain`, stored on the phone and
  not in iCloud. In **GitSync**, sign in to GitHub, pick the repository and clone it straight into
  that folder. In Shortcuts, run GitSync's *Sync Now* when Obsidian is opened or closed.

Signing in to GitSync through GitHub may give it access to all your repositories. A GitHub token
limited to this one avoids that.

## 3. Give the server a read-only key

On the server. `ARCHIVUM_APP` is the folder with Archivum's code and `VAULT_SYNC` a new
folder for this sync.

```sh
umask 077
mkdir "$VAULT_SYNC"
ssh-keygen -q -t ed25519 -N "" -C "archivum read-only" -f "$VAULT_SYNC/deploy_key"
curl -fsS https://api.github.com/meta | python3 -c 'import json, sys; [print("github.com", key) for key in json.load(sys.stdin)["ssh_keys"]]' > "$VAULT_SYNC/known_hosts"
```

Add the public half to this one repository. Without `--allow-write`, it can only read.

```sh
gh repo deploy-key add "$VAULT_SYNC/deploy_key.pub" --repo "$GITHUB_USER/second-brain" --title "Archivum (read-only)"
```

Save the sync script. It ignores the account's own Git settings on purpose: a rule there that
rewrites GitHub addresses would use the account's full GitHub login in place of this key.

```sh
cat > "$VAULT_SYNC/sync.sh" <<EOF
#!/bin/bash
# Pull the vault from GitHub and sync it into Archivum.
set -euo pipefail
A=$ARCHIVUM_APP; V=$VAULT_SYNC
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="ssh -i \$V/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=\$V/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=20"
[ -d "\$V/second-brain" ] || git clone -q "git@github.com:$GITHUB_USER/second-brain.git" "\$V/second-brain"
git -C "\$V/second-brain" fetch -q origin main
git -C "\$V/second-brain" reset -q --hard origin/main
exec "\$A/.venv/bin/python" "\$A/scripts/sync_vault.py" --repo "\$V/second-brain"
EOF
chmod 700 "$VAULT_SYNC/sync.sh"
```

## 4. Issue the sync credential

With `ARCHIVUM_DB` set as for the service and `ARCHIVUM_URL` the server's local address. The
token goes straight into a file only your account can read.

```sh
umask 077
printf 'ARCHIVUM_URL=%s\nARCHIVUM_TOKEN=%s\n' "$ARCHIVUM_URL" "$(cd "$ARCHIVUM_APP" && .venv/bin/python -m archivum_v2.vault private:owner second-brain | tail -n 1)" > "$VAULT_SYNC/sync.env"
```

It can sync this one vault and do nothing else. The name stays private for ever.

## 5. Turn it on

First check that no agent already may read pages: under Agents in the console, none should
say *can read vault pages*. Then add this to the service's settings and restart it.

```ini
ARCHIVUM_VAULT_AUDIENCES=private
```

Sync once by hand:

```sh
( set -a; . "$VAULT_SYNC/sync.env"; "$VAULT_SYNC/sync.sh" )
```

Then every ten minutes, with two files in `~/.config/systemd/user/`. Replace `VAULT_SYNC`
with the folder's full path.

```ini
# archivum-v2-vault.service
[Unit]
Description=Sync the private vault into Archivum
[Service]
Type=oneshot
UMask=0077
EnvironmentFile=VAULT_SYNC/sync.env
ExecStart=VAULT_SYNC/sync.sh
TimeoutStartSec=300
```

```ini
# archivum-v2-vault.timer
[Unit]
Description=Vault sync every 10 minutes
[Timer]
OnBootSec=3min
OnUnitActiveSec=10min
[Install]
WantedBy=timers.target
```

```sh
systemctl --user daemon-reload
systemctl --user start archivum-v2-vault.service
systemctl --user enable --now archivum-v2-vault.timer
```

`journalctl --user -u archivum-v2-vault.service` shows each sync. A run counts as failed when a
page was held back because it looks like it holds a credential; the other pages still sync.

## 6. Choose who can read it

Only you can, at first. Allow each agent under Agents in the console, where *Allow pages* is
separate from *Allow sessions* and shows only while the vault is on.

## Undoing things

- **Stop syncing**: `systemctl --user disable --now archivum-v2-vault.timer`, revoke
  `vault sync: second-brain` under Agents, and delete the key in the repository's settings.
- **Hide the pages**: take `private` out of `ARCHIVUM_VAULT_AUDIENCES` and restart.
- **Remove a page**: delete it in Obsidian. It leaves search at the next sync, but stays in Git
  history and in earlier database backups.
- **A leaked password**: change it first. Removing the page does not undo the leak.
