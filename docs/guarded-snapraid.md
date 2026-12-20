# Registered guarded SnapRAID workflow

Media Manager includes and installs all three commands:

- `/usr/local/sbin/snapraid-guarded` — preflight, diff, check-sync, sync or scrub.
- `/usr/local/sbin/snapraid-guarded-sync` — guarded sync.
- `/usr/local/sbin/snapraid-guarded-scrub` — guarded scrub.

The wrappers and coordinator use the repository's `snapraid_guarded.py` engine.
No externally maintained shell script is required. OMV still needs its system
SnapRAID binary, mount utilities, working shares and an **initialized** SnapRAID
configuration with existing parity/content files. Installation does not bootstrap
or reinitialize parity, format disks, alter media or start SnapRAID work.

## Installation and existing scripts

Outside active maintenance/backup/SMART work, run `sudo ./install.sh` on the media
host first, then OMV. OMV setup installs the engine, records/validates the registered
layout and installs the three wrappers before enabling the existing coordinator.

Fresh installs register the data/parity paths, logical labels, filesystem UUIDs,
mount targets, filesystem types, filesystem roots and content metadata selected by
`/etc/snapraid.conf` or the existing `snapraid_config` setting. OMV's root-owned
configuration symlink is supported: every parent directory and the regular target
must be root-owned and not group/other writable. Symlink mode 0777 is normal and
is not a target permission. The installer reads it without chmod/chown or link
replacement. Native commands receive the validated canonical target; retargeting
the alias during the workflow blocks work. Dangling/looping or non-root-owned
links and writable paths fail closed. Private registrations/helper files still
reject links. Filesystems must be
mounted read/write on separate block storage; root-filesystem fallback is refused.
XFS, ext4 and Btrfs registrations are supported. Unsupported/ambiguous or missing
mount identities fail closed. The registration is root-owned mode 0600 at
`/etc/media-manager-snapraid.json`. Repeated setup validates it rather than adopting
a replacement disk or changed topology.

For the recognized legacy five-data/one-parity XFS workflow, setup parses literal
settings without executing/sourcing shell code. It verifies the original UUIDs
against the live mounts and preserves the change limits, scrub percentage/age,
required exclusions and configuration path. It compares executable code against
the known template after normalizing comments and explicitly registered settings;
unknown/custom code and wrapper arguments require review. Existing originals are
archived by content hash under `/var/lib/torrent-guard-maintenance-array/` before
replacement. Interrupted installs can resume; archives and registration are retained.

Bundled v4.13 helpers report added and moved files without a count cap and limit
removals to 100. Fresh registrations cap copied/relocated at 250, restored at 50
and updated at 100. Existing registrations retain their saved values on disk.
The helpers accept legacy `added` and `moved` fields, apply the 100-file removal
limit regardless of the stored value, and use saved limits for updated, copied,
restored and relocated files. Removed+updated must stay below 5% of existing
protected files by default. See the [array safety policy](array-safety.md) for
the percentage denominator and exclusions. Monday and standalone scrubs use
the registered percentage and minimum age (defaults of 8% and ten days).
Only extra [catch-up scrubs](maintenance.md#automatic-scrub-catch-up) use
`-p new` without an age cutoff. Both plans pass through the same locked
preflight, diff, integrity and verification checks. `/recordings/` and
`/downloads/` remain required excludes. Configuration must match the exact saved
topology and nonempty metadata, with at least 1 GiB free for private operation logs.
The installer never rewrites the native SnapRAID configuration to satisfy checks.

## Why the repeated calls were removed

The old coordinator called `check-sync` (status+diff), then the shell sync repeated
status+diff. Its post-sync status was followed by another status for catch-up;
scrub then read the same parity status again. Post-scrub observations could also
be repeated for coverage/notifications.

The bundled normal combined session is now:

```text
status → diff → sync → status → diff → scrub → status
```

The gate and actual sync form one synchronous in-process transaction with stable
guarded and array/USB exclusion locks. Existing thresholds and mount identities
are revalidated at the parity-write boundary. The post-sync status both verifies
sync success and supplies the catch-up decision. While that same workflow retains
its locks, scrub can reuse verified parity status, but it still takes a **fresh
diff** to detect file changes since sync. Post-scrub status both validates completion
and measures coverage. Coverage and Pushover reuse these verified readings within
the invocation. No historical file or previous-process cache authorizes a new job.

For a [scheduled scrub after sync](maintenance.md#files-changed-after-sync),
the bundled engine can return a validated change report before launching scrub.
It rechecks the limits, preflight and integrity ledger under the writer locks.
OMV validates the report against the saved array and percentage policy before
recording the cancellation. No exit code or exception text alone qualifies.
Missing, contradictory or duplicate counts, errors and unsynchronized parity
retain the hold. The same coordinator audit stays open through the scrub gate.

An already synchronized array can skip the sync operation. A standalone scrub,
retry or restarted coordinator collects fresh pre-status; recovery may therefore
need extra observations. Blocked/failed/incomplete checks preserve maintenance
holds. Failed-job alerts may collect fresh status for diagnosis. These are needed
observations, not unconditional duplicate daily checks.

Every actual SnapRAID invocation retains separate `.console.log` and `.detail.log`
files in `/var/log/snapraid-guarded`. Locks are inherited by SnapRAID child processes;
a kernel-blocked child cannot outlive writer exclusion. Other clients and manual
SnapRAID commands still require operator coordination.

## Changes and recovery

Keep the registration, archived scripts, journals and lock files. Do not delete
or regenerate registration to approve a replacement disk or changed topology.
Review and update explicit identities/policy outside maintenance after verifying
the intended physical array. A failed upgrade leaves original media and archived
scripts intact; fix the reported problem and rerun the installer.

Legacy verify-only maintenance installers do not migrate the guarded workflow.
Use master setup. Explicit uninstall removes exact packaged wrappers/engine while
preserving the native array, registration and archived originals for review.

## v4.6 locks, diagnostics and held-helper repair

The compatible native lock remains `/run/lock/snapraid-guarded.lock`. A root-owned
`/run/lock` may be writable when its sticky bit is set (normally mode 1777).
All other application lock directories remain root-owned and not group/other
writable, even if sticky. Lock files must be root-owned protected regular files.
No system directory permissions are changed, and existing lock inodes are never
unlinked or replaced. Opens refuse symlinks; exclusive flock remains nonblocking,
and child processes retain inherited exclusion descriptors.

Before native lock acquisition or any preflight check, the engine opens a daily
root-private `YYYYMMDD-coordinator.log` in `/var/log/snapraid-guarded`. It records
checks and their outcomes, exception type/message, expected/observed mount
identities and metadata ownership/mode/size. It never dumps credentials,
environment variables, SSH key contents or notification configuration. Treat
these local logs as private: they include filesystem paths and UUIDs.

If the normal destination cannot safely be opened, the fallback is
`/var/lib/torrent-guard-maintenance-array/logs/YYYYMMDD-coordinator.log` under the
existing protected array state directory. Unsafe directories/files/symlinks are
left untouched. A fallback audit does **not** bypass the original operation-log
permission/free-space gates or authorize SnapRAID. If neither destination is
safe, work stops and reports that no safe log destination exists.

Optional `log_retention_days` in `/etc/media-manager-snapraid.json` accepts an
integer from 1 through 3650, default 30. At audit startup, only expired owned,
regular generated coordinator/console/detail logs are pruned; unfamiliar files
and symlinks are preserved. Retention applies to each destination when used.
The maintenance journal retains a bounded sanitized failure reason and the
actual audit path. Pushover includes that reason/location; the dashboard shows
the reason (with filesystem paths redacted) via the existing cached restricted status channel. Upgrade both
helpers for the new status field. Repeated failed ticks keep the recorded cause,
do not repeat preflight and deduplicate alerts; an explicit retry creates a new
attempt. Existing old failures cannot retroactively recover an exception/log.

### Repair an existing failed hold without restarting apps

Normal installation still refuses active maintenance. To update only the
already installed helper bundle during a **failed** hold, first confirm no
maintenance, SnapRAID, backup or SMART worker remains running. From the checkout
on each host, fast-forward as the checkout owner, then repair **media first, OMV
second**:

```bash
git pull --ff-only
# On the media host:
sudo python3 install.py media --no-update --repair-held-helpers
# On OMV, in its own updated checkout:
sudo python3 install.py omv --no-update --repair-held-helpers
```

Use the direct Python command so an older launcher cannot reject the new flag.
A dirty/diverged checkout needs reconciliation; never reset it to force an update.
The media agent must have a matching active marker and recorded OMV failure.
Existing public markers intentionally omit the session ID. Repair compares their
published detail and optional reports with the root-private journal before and
under locks, while rechecking the private session. Explicit conflicting marker
sessions, missing/inactive markers and mismatched reports still refuse repair.
The corrected v4.6 rerelease supports these existing markers without rewriting
either file; if you saw "Helper repair requires a matching active Guard marker",
update this checkout with `git pull --ff-only` and repeat the repair command.
OMV must have a failed job, no running job and no restoration in progress.
Repair rechecks processes/session under the setup/journal/watcher/observer/backup/
array locks, plus the compatible native guarded lock on OMV. Busy or uncertain
state refuses repair. No lock is removed to make it available.

Repair replaces helper code only. It does not run array preflight, change
registrations/schedules, deploy Guard, retry jobs, restore policies or restart
containers. Both journals, completed jobs, original container states and safety
holds remain intact. After repairing the cause and reviewing the logs, authorize
recovery deliberately on OMV:

```bash
sudo /usr/local/sbin/media-maintenance retry --confirm-jobs-stopped
```

The next scheduled tick performs fresh checks and resumes the saved plan. A
completed sync is preserved when retrying a failed scrub. Use normal installation
after recovery to deploy the updated dashboard/container; publication alone does
not deploy either production host.
