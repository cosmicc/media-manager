# Upgrade to media-manager v3.0

The app and GitHub repository are now named `media-manager`. Docker's project,
service, container and local image names are also `media-manager`. The version
remains 3.0 and includes integrated Thursday USB backups, power management and
monthly size/timestamp verification after the first Thursday backup.

## Existing installations

Keep your existing checkout directory, `.env`, state bind, SQLite journals, logs,
SSH keys, registrations, SMART history and maintenance configuration. Their
existing filenames and paths intentionally remain unchanged, including
`/config/torrent-guard`, `/state/torrent-guard.sqlite3` and the installed
`/usr/local/sbin/torrent-guard-maintenance` helper. Do not rename or delete these
files, create a second state directory, or run `docker compose down -v`.

Outside active maintenance, update the existing checkout on each host:

```bash
git remote set-url origin https://github.com/cosmicc/media-manager.git
git pull --ff-only
```

If you use SSH for Git, use `git@github.com:cosmicc/media-manager.git` instead.
Run `sudo python3 install.py media` on the media host first, then
`sudo python3 install.py omv` on OMV. Existing checkout directory names do not
need to change. The repository's old URL redirects, but update automation to the
new URL explicitly.

The media installer detects the old container and reuses its state bind,
credentials, numeric IDs, status binding/port and standard cleanup overrides.
It validates configuration and builds the replacement before downtime. It then
disables the old container's automatic restart, stops it, verifies exit and starts
`media-manager`. Only after the new container passes its healthcheck does it remove
the old stopped container metadata, without removing volumes or data. A failed
build leaves the old container running. A failed replacement retains the stopped
old container for recovery; retrying supports a stopped old container and a new
container only when both use the same state bind. Ambiguous dual deployments
refuse to proceed. Never start both against the same journal.

If Nginx addresses the app by Docker hostname, change its upstream to
`media-manager:8080` and ensure it uses the new Compose network (normally
`media-manager_default`) or your explicitly shared network. A host-IP/port upstream
retains its existing binding. Preserve authentication, TLS, allowed proxy peers
and `STATUS_PUBLIC_ORIGIN`; an existing external hostname need not change.
Update Portainer stacks, scripts and monitoring commands that name the container.

```bash
docker compose ps
docker compose logs -f --tail=100 media-manager
docker compose exec media-manager python /app/guard.py --healthcheck
```

For manual deployments, stop the old container before creating the renamed
service, retaining its state and restart/rollback information. Prefer the installer
for the validated transition. On a failed transition, inspect both containers and
their state mounts before rollback; stop the new container before restarting the
old one, and restore the old restart policy deliberately. Never use volume removal
as recovery.

OMV upgrades rebrand only the exact known cron/guarded-adapter blocks; changed
operator scripts are preserved for review. Existing restricted SSH commands and
helper paths continue working. Upgrade both hosts before enabling the new backup
phase; follow [backup setup](media-backup.md) and [USB compatibility testing](media-backup-power.md).
