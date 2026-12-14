# Weekly OMV media backup

media-manager's optional media backup is a capacity-limited, single-copy USB
mirror. It runs **on OMV**, after every SnapRAID job planned for the selected
weekly maintenance session. The default day is **Thursday**, independently of
Monday scrub and automatic catch-up. There is no fixed backup start time.

**Cleanup happens first.** Backup-only files are permanently removed before
new versions are copied. A failed transfer can therefore leave neither version
on USB. This is not version history, ransomware isolation or an undelete system.
Production movie/TV files are read only and are never renamed or removed.

## Architecture and schedule

OMV retains its every-minute coordinator. New Thursday sessions snapshot the
backup configuration and slot date in the existing private maintenance journal.
Sync → optional scrub → production health observations → media backup → final
production health/source checks → verified app restoration. Sonarr and Radarr
stay stopped throughout. qBittorrent can continue downloading. A Thursday session
finishing Friday still runs its Thursday backup. Repeated cron calls, restarts
and lost finish replies do not repeat completed work. Old active sessions keep
their original plans; installing code does not append a backup to them.

When [post-sync changes within limits](maintenance.md#files-changed-after-sync)
cancel a scrub, an already planned backup or monthly verification still runs
after the usual production checks. A failed scrub still blocks USB work.

A missed weekly session is recorded when a later daily session observes the gap;
it does not launch a late automatic backup. Logs and the status panel report
missed slots. Use `backup-run` for a coordinated manual run. **Manual runs and
retries never satisfy or cancel Thursday's automatic slot.** Configuring Monday
warns about overlap with weekly scrub; catch-up overlap is allowed.

The worker inherits both the coordinator lock and the existing standalone lock
`/run/lock/omv-media-backup.lock`. Its Linux PID, boot ID and start ticks are saved
before writes are authorized. Loss of its coordinator requests cancellation at
checkpoints. A worker blocked in kernel I/O can retain the locks and maintenance
hold until the kernel returns. Timeouts never claim immediate I/O interruption.

Guard receives no SSH keys, Docker socket, block devices, USB mount or production
write access. The Docker-host restricted agent adds `media_backup` and bounded
`backup_status` messages, checks container identities and flushes NFS before
backup authorization. An old agent rejects the new action before copying starts.
HTTP requests only read the published status; they cannot launch any backup job.
Other media writers and independent administrative SnapRAID commands must also
be kept out of the maintenance session. The backup checks process absence before
starting; external jobs must not be started afterward.

## Upgrade both hosts

Do this outside active maintenance. Never remove either maintenance journal or
Guard's `/state`. After this version is merged/released, in each existing checkout:

**Media Docker server first:**

```bash
sudo python3 install.py media
```

**OMV server second:**

```bash
sudo python3 install.py omv
```

For an explicitly checked-out feature revision or source archive, use
`sudo python3 install.py media --no-update` and then
`sudo python3 install.py omv --no-update` on the respective hosts. This deliberately
uses that revision; it does not fetch `main`. Do not change revisions during an
active session. OMV needs Python 3.10+, util-linux (`findmnt`, `lsblk`), `sync`,
smartmontools and systemd tools for migration. The master OMV installer can install missing disk utilities; see the [power guide](media-backup-power.md).

The OMV installer adds only its dedicated USB health cron file. Its minute tick
checks **07:00 America/New_York** and a saved date slot, avoiding dependence on
cron's timezone or unsupported `CRON_TZ` directives. No separate weekly backup
timer is installed. Existing production-array monitoring remains independent.
Fresh configurations leave media backup disabled until explicit registration and
enablement. Existing deployments are not automatically migrated or run.

`backup-status` reads local configuration and cached reports without probing or
changing disks. If it reports `No module named 'maintenance'`, the installed
helper has the earlier module-resolution defect; this does not establish that
registration is missing. The corrected helper exposes its running coordinator to
the backup modules under that name. Upgrade both helper bundles to v3.2 or later,
outside active maintenance; no configuration or journal reset is needed.

## Migrate the existing v1.3 installation

1. Check both hosts' maintenance status is inactive. Let any standalone transfer
   or health service finish. Do not force-stop a storage operation.
2. Ensure the legacy `/etc/omv-media-backup/settings.json` still contains its
   registered source identities, all physical mergerfs data mounts, USB UUID and
   root-v1 layout. Verify trusted device identity using `lsblk` and the existing
   configuration. Do not reformat, re-adopt or move the USB media.
3. On OMV, run:

```bash
sudo /usr/local/sbin/media-maintenance backup-migrate --confirm --enable-backup \
  --smart-device /dev/disk/by-id/YOUR_VERIFIED_USB_DISK --smart-device-type sat
sudo /usr/local/sbin/media-maintenance backup-status
sudo /usr/local/sbin/media-maintenance backup-preview
sudo /usr/local/sbin/media-maintenance backup-health
sudo /usr/local/sbin/media-maintenance backup-notify-test
```

Use the physical whole-disk by-id path, not a partition suffix. The override must
resolve to the parent of the registered USB filesystem; mismatch refuses SMART.
Omit the override flags when tested automatic detection works. See the separate
[installation-specific example](media-backup-example.md) for the supplied values;
they are not application defaults.

Migration acquires the standalone lock and refuses active/unknown legacy services.
It archives configuration, executable, reports, state, baselines and systemd units
under `/var/lib/torrent-guard-media-backup/legacy-archive/`. It then disables both
legacy timers, previews inventories without media writes, preserves the registered
layout and identities, and validates required USB SMART before enabling Thursday.
It never starts a destructive backup. Existing valid media-manager Pushover keys
win; `--migrate-pushover` explicitly permits copying old keys only when no current
keys are populated. Keys are never printed. Keep config and archives private.

A failed migration can leave legacy timers disabled and archived files present;
it does not enable the backup. Fix the reported problem and rerun. Successful
migration has an idempotent receipt; it does not continually re-import legacy
settings. Change the integrated configuration afterward. Do not run the legacy
executable again following migration. A real hardware preview/SMART validation
is required even if automated fixture tests pass.

## New installation registration

In root-owned mode-0600 `/etc/torrent-guard-maintenance.json`, add a disabled
`media_backup` object with the movie/TV source paths and mergerfs pool. Preserve
all existing SSH, Pushover and SnapRAID settings. Register every physical data
mount explicitly:

```bash
sudo /usr/local/sbin/media-maintenance backup-register --confirm \
  --backup-mount /actual/usb/mount \
  --require-mount /actual/data1/mount --require-mount /actual/data2/mount
```

Repeat `--require-mount` for **every** mergerfs data branch. Registration inventories
sources and checks mount separation. It creates only missing category/metadata/
staging directories and a matching ownership marker on the USB; existing media
is preserved. Unknown metadata, symlinks and changed identity are refused.
Set the verified physical `smart_device` by-id alias and explicit `smart_device_type`,
then run preview and health before explicitly setting `enabled: true`. Never add the
backup USB to mergerfs or SnapRAID. Registration and migration require inactive
maintenance; neither changes `/etc/fstab` or OMV filesystem configuration.

## Configuration

Use one flat `media_backup` object inside the existing OMV configuration. The
recommendation file's nested example is represented by the validated settings
below; there is no competing configuration file. Values are frozen per session.
Unknown option names are rejected so spelling mistakes cannot silently disable
protection. Required identities come from registration/migration, not guesses.

| Setting | Default / meaning |
|---|---|
| `enabled` | `false`; explicit enablement after registration |
| `weekday` | `thursday`; lowercase weekday name, Eastern time |
| `sources` | `movies` and `tv_shows`, absolute configured source paths |
| `source_mounts`, `required_mounts` | Preserved registered identities |
| `backup_mount`, `backup_uuid` | Required registered whole EXT4/XFS filesystem |
| `layout` | `root-v1`; `movies/`, `tv_shows/`, `.omv-media-backup/` |
| `mergerfs_pool` | Configured absolute pool path |
| `reserve_gib`, `scratch_gib` | `50`, `1`; reserve must exceed scratch |
| `delete_stale`, `max_stale_percent` | `true`, `15`; per-category count **or** logical-byte threshold |
| `allow_tv_eviction_for_movies` | `false`; explicit opt-in, retained during migration |
| `verify_new_files` | `false`; optional staged-file SHA-256 readback |
| `smart`, `smart_required` | `true`, `true`; required SMART cannot be disabled |
| `smart_device`, `smart_device_type` | Verified whole-disk by-id alias and explicit bridge type; required for the default managed power policy |
| `smart_poll_seconds` | `300`; background queries during transfer and cooling |
| `temperature_warn_c` | `45`; warning |
| `temperature_pause_c` | `55`; suspend copying and destructive operations |
| `temperature_resume_below_c` | `45`; resume **strictly below** this value |
| `temperature_abort_c` | `60`; abort the USB backup |
| `max_thermal_pause_seconds` | `3600`; maximum continuous cooling pause |
| `daily_health_enabled`, `daily_health_time` | `true`, `07:00`; Eastern independent USB health |
| `bandwidth_mib_per_second` | `0`; unlimited, otherwise positive integer MiB/s |
| `transfer_stall_seconds` | `900`; thermal pauses/throttling excluded |
| `progress_interval_seconds`, `mount_check_seconds` | `10`, `30` |

The copy policy preserves atomic staged replacement, optional checksum verification,
movie priority, space-releasing replacements first, and complete current movie
coverage before TV. Expected TV capacity skips do not alone fail a backup. With
explicit eviction enabled, current TV copies can be removed in reverse relative
path order to fit movies. Source TV files remain intact. The reserve can be
borrowed temporarily for atomic replacement with the scratch floor intact.
Size/whole-second-mtime matches are a quick check, not proof of identical content.

## Health and failure recovery

SMART reads use smartmontools JSON, including 7.3 device-statistics pages and
Seagate packed attribute 188 counters. Unsupported optional commands and historical
error-log exit bits are separated from current health failures. Missing fields
are named and never treated as zero. Required temperature, serial and sector/
transport counters must be present. The configured by-id override is checked
against the registered filesystem parent before trusting any report.

Accepted baseline identity includes physical serial and filesystem UUID. Stable
historical timeout/reset counters do not alone fail a run. Increases latch failure
without advancing the accepted baseline. Pending/uncorrectable sectors and current
SMART failure remain blockers. After investigating hardware and preserving reports,
explicitly acknowledge a new healthy baseline:

```bash
sudo /usr/local/sbin/media-maintenance backup-acknowledge --confirm
```

This archives the old baseline. It cannot accept current pending/uncorrectable
sectors or unavailable/failing SMART. It does not reset drive hardware counters.
No command resets USB, power-cycles hardware, repairs filesystems or formats disks.

The independent daily check can use a connected unmounted disk via its registered
filesystem UUID. It does not query concurrently with a backup's own monitor and
never blocks production sync/scrub just because the USB disk is unhealthy. A missed
07:00 minute is not automatically made up later; use `backup-health` explicitly.

USB-only failure/cancellation records failure, confirms worker exit, checks source
mounts and fresh production-array SMART, and then restores only originally running
apps and their original restart policies. The overall session retains its USB
failure result. SnapRAID failure, uncertain production storage, changed containers
or a possibly live worker retain the maintenance hold. Never delete journals or
manually clear the hold to bypass these checks.

```bash
sudo /usr/local/sbin/media-maintenance backup-cancel
# If the coordinator/host crashed, inspect actual processes/storage first:
sudo /usr/local/sbin/media-maintenance backup-recover --confirm
# After safe restoration and correcting the cause, enter a new coordinated hold:
sudo /usr/local/sbin/media-maintenance backup-retry
```

`backup-cancel` uses PID identity and a Linux pidfd, so it cannot signal a reused
PID. It requests cooperative termination; uninterruptible I/O can delay exit.
`backup-recover` requires worker absence and the free standalone lock before
attempting restoration. It never reruns completed sync/scrub. Generic maintenance
`retry` cannot reopen an interrupted USB worker. An explicit manual preflight
failure remains held for review and explicit retry.

## Manual commands and monitoring

All commands below run as root on **OMV**. Preview reads inventories; verification reads media and updates its reports/power state;
manual execution creates the same remote app hold as weekly execution and rejects
an already active session.

```bash
sudo /usr/local/sbin/media-maintenance status
sudo /usr/local/sbin/media-maintenance backup-status
sudo /usr/local/sbin/media-maintenance backup-preview
sudo /usr/local/sbin/media-maintenance backup-run
sudo /usr/local/sbin/media-maintenance backup-verify
sudo /usr/local/sbin/media-maintenance backup-verify --full
sudo /usr/local/sbin/media-maintenance backup-health
sudo tail -f /var/lib/torrent-guard-media-backup/backup.log
```

After reviewing an expected mass deletion, a **single explicit manual run** can use
`backup-run --allow-large-delete`. `--allow-tv-eviction` likewise affects only that
manual run. Neither overrides source/mount identity, SMART, thermal or coordination
gates. A preview never consumes a weekly slot or deletes staging/media files.

Private local `progress.json`, `last-run.json`, `last-success.json`, `last-health.json`,
`smart-baseline.json` and bounded rotating `backup.log` survive USB disappearance.
Failure reports include bounded recent kernel diagnostics; they can contain private
paths, so do not publish them unredacted. File-level operations stay in the private
audit. Reports show transferred bytes once per transfer, counts, coverage and
current/initial/final/peak temperature. Missing final readings stay unavailable;
last-good samples are separate. Staging files are cleaned only on a healthy later
run and only within the registered metadata directory.

Pushover uses the existing OMV credentials, records attempts before best-effort
HTTPS delivery and splits long reports into bounded parts. Delivery failure never
authorizes a job or changes restoration safety. Examples (illustrative):

```text
Media backup starting
omv-example; trigger weekly
Available 724.0 GiB; reserve 50 GiB
SMART passed; temp 36C; pending 0, realloc 0, uncorrect 0...

Media backup complete
Result: complete; elapsed 12720 seconds
Transferred: 284.60 GiB
movies: added 37, replaced 14, upgraded 22, unchanged 1000, deleted 23...
tv_shows: added 112, replaced 84, upgraded 0, unchanged 2000, evicted 42, skipped 1450
Peak 48 C; samples 43; thermal pauses 0; paused 0 seconds
```

The navy/cyan dashboard adds schedule, current transfer/file progress, coverage,
USB capacity, temperatures/history, sector/transport counters, recent results and
verified application running states. Its observations are sanitized and cached;
stale data is labeled and missing measurements are dashes. It offers no backup
control buttons. Full filenames/paths, serials, credentials and kernel logs are
not sent as unrestricted privileged status data.

## Legacy cleanup and rollback

Only after a successful **integrated coordinated** backup and hardware validation:

```bash
sudo /usr/local/sbin/media-maintenance backup-cleanup-legacy --confirm
```

Cleanup refuses active services and removes only byte-identical archived legacy
units/executable. Custom drop-ins or changed files need manual review. It preserves
legacy configuration/reports, integrated history, USB metadata/media, OMV filesystem
configuration and independent Proxmox backups. No integrated code depends on the
old executable.

To roll back outside maintenance:

```bash
sudo /usr/local/sbin/media-maintenance backup-rollback --confirm
```

Rollback disables integrated backup and legacy timers, restores archived legacy
units/executable if absent, refuses overwriting changed files, and leaves schedules
disabled for review. Legacy configuration/state were never removed. Archived copies
also remain available. Do not blindly restore an old media-manager maintenance
journal or helper during an active session. If reverting application code, use a
reviewed previous checkout/archive with `--no-update` on both hosts while inactive;
preserve the journals, configuration and backup histories. Decide explicitly which
single scheduler to enable afterward.

## Disaster recovery and validation limits

After production pool loss, disable backup scheduling and do not mirror the damaged
or partially restored source. Mount USB read-only where possible. Its ordinary
`movies/` and `tv_shows/` trees require no backup software to read. Preview recovery
copies with `rsync -avhn --ignore-existing USB/movies/ RESTORED/movies/` and the TV
equivalent, substituting verified paths. Review before removing `n`; never use
`--delete` for recovery. Explicitly compare damaged surviving files separately.
Validate restored production mounts before parity sync or re-enabling backup.

Automated tests use disposable files, synthetic SMART/block devices, mocked Docker,
SSH and SnapRAID, plus real fork/lock supervision. They do not prove your USB bridge,
XFS behavior, all five physical mounts, hardware counters, NFS flushes or container
restoration on the real servers. Test preview, required SMART, a disposable-data
coordinated copy/cancellation, real notification delivery and both host status
views before relying on unattended backups. Destructive tests must never use
production media. Same-UID/root processes and other storage administrators remain
outside the mirror's filesystem-race protection boundary.

The guarded adapter and USB worker also share the private `media-array.lock`,
preventing external guarded sync/scrub launches during copying. Raw SnapRAID
commands bypassing the guarded entry points still require administrator exclusion.
If migration finds a legacy counter incident, it saves the validated registration
**disabled** so `backup-acknowledge --confirm` can operate after hardware review.
Rerun migration with the same flags afterward; enablement still requires fresh
successful SMART validation.

A changed physical serial for an already accepted filesystem UUID fails closed.
Intentional filesystem identity changes archive the previous baseline rather than
overwriting its evidence; explicit healthy acknowledgement remains required for
unresolved incidents. Public failure reasons use fixed codes; exact diagnostics
remain private.

## Disk power and monthly verification

New 3.0 sessions manage the registered USB wake/mount/unmount/standby lifecycle.
Monthly verification defaults to the Monday after the first successful scheduled
Thursday backup, using its saved inventory and a separate supervised power cycle.
Manual backups leave that slot independent. Daily SMART uses non-waking guards and preserves historical readings
while the disk sleeps. See the [power workflow](media-backup-power.md) for all
configuration, compatibility testing, dependencies, CLI commands and limitations.
No production disks receive this policy; no Guard privileges/mounts are added.

## Monthly verification on the following Monday

Thursday copying stays unchanged. New sessions default to verification on the
Monday following the first **successful scheduled backup** of each backup month,
after all of Monday's planned SnapRAID jobs and production health observations.
Failed/missed Thursday backups do not consume the month: the next successful
scheduled backup can supply its inventory and reserve the following Monday.
Manual backup runs do not consume these automatic slots.

The successful backup saves an immutable SQLite inventory under private OMV state
`/var/lib/torrent-guard-media-backup/verification-manifests/`, bound to its session,
original scheduled backup date, verification month and registered USB UUID.
Monday checks the USB against this inventory, not the later source library.
Default verification checks actual backup file sizes and timestamps. Optional
full checksums save SHA-256 references on Thursday (from matching source files,
or retained backup files without a matching source); Monday hashes the USB files
against those saved references. Existing copy-time verification remains unchanged.
Metadata-only verification does not certify byte contents or full library coverage.

Monday uses a verification-only supervised worker; it does not copy, remove stale
files or evict TV. It keeps the app hold, process-identity/lock/SMART/thermal and
production restoration checks. It wakes/mounts USB only after sync/scrub, saves
reports/final SMART before reaping, then normally unmounts and verifies standby.
Its `last-verify.json` is separate from Thursday's `last-run.json`/`last-success.json`.
Private inventories are retained as evidence; no browser operation reads them.

In the existing `media_backup.monthly_verification` settings:

```json
{"enabled": true, "full_checksums": false, "weekday": "monday"}
```

The Monday default also applies when older configuration omits `weekday`. No new
cron job is needed. `weekday: "after_backup"` explicitly retains the earlier
first-week combined backup/verification behavior. Existing Monday-backup setups
that omit the new setting retain that combined mode to avoid two USB tasks on the
same day; an explicit Monday verification with Monday backups is rejected.

Already active sessions retain their frozen plans. New daily sessions preserve
queued original dates and inventory IDs across restart/day/month boundaries. A
verification slot belongs to the backup month even when its Monday is in the next
month. A missed Monday is marked missed, without running late on Tuesday; an
actual failed verification is terminal until explicit review/retry. `backup-retry`
after a verification failure retries verification against the same saved inventory,
never silently changes it into a backup. Later backups may legitimately supersede
that old inventory, so retain the failed report and review before retrying.

Upgrade the media helper/container first and OMV second, outside active work.
Both helpers are needed for the extended schedule and verification status fields.
Existing configuration, registrations, media and journals remain in place.

## Live dashboard status (4.0)

Upgrade both helpers, media first then OMV, outside active maintenance. The OMV
installer installs a separate minute-by-minute USB observer; it runs even while
sync/scrub/backup occupies the coordinator. The restricted media agent accepts
validated telemetry before the first maintenance session and writes a separate
public sidecar. This cannot stop/start apps, modify journals, clear a hold or
certify restoration. Idle publishers use current settings, while active sessions
retain their frozen configuration. No registration reset is needed.

USB live monitoring now requires a visible dashboard tab. The media host accepts
protected viewer heartbeats; OMV checks that demand once per minute through its
existing SSH channel and skips device queries when nobody is viewing. Scheduled
backups, verification, required SMART and production-array safety are unaffected.
Upgrade the app and both host helpers together, media first then OMV, outside
active maintenance. The first live observation arrives on the next minute tick.

## Extra USB capacity needed (4.1)

When capacity blocks or skips files, progress and the saved backup report include
`capacity_shortfall`: remaining file count/logical bytes and estimated additional
capacity, reserve and scratch bytes. The estimate uses the already scanned source
and current destination inventories while USB is mounted. Missing or outdated
movie/TV files count, including TV files not attempted after a movie capacity
failure. Existing same-path files contribute only their conservative reclaimable
allocation; shared hardlinks are not credited. No future deletion or eviction is
assumed.

The calculation follows normal copy order, budgets each rounded allocation and
8-MiB copy headroom plus staging scratch, and preserves the desired reserve after
copying. Shared/reflink extents, filesystem metadata and later library changes can
change the true requirement, so the UI explicitly labels this an estimate. It
does not change copying, deletion, eviction or reserve policy. No new disk scan
runs from HTTP/status publication or after standby. Older saved reports do not
gain invented values; the estimate appears after a new backup with omissions.

## Whole-session cancellation (v4.7)

`media-maintenance cancel --confirm-jobs-stopped` closes an idle failed/paused
maintenance session; it does not signal a live or thermally paused USB worker.
Unfinished backups/verification remain cancelled, with future eligible obligations
and immutable saved inventories retained. It does not wake, unmount or power down
USB; inspect any interrupted USB power cleanup separately. See
[maintenance cancellation](maintenance-cancellation.md).
