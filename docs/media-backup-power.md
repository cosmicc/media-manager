# USB backup power management

The registered backup USB stays connected to OMV but normally spends the week
**unmounted and in standby**. Power management was integrated in **3.0**; it never controls mergerfs, SnapRAID data/parity or the
OS disk. Nothing in this guide requires new Guard container privileges or mounts.

## Lifecycle and safety

A weekly or manually coordinated backup acquires the existing maintenance,
standalone-backup and array-writer locks, confirms the remote app hold and planned
SnapRAID completion, then wakes and mounts the registered USB. Full SMART and
normal source/destination validation still precede copying. Missing USB storage
never becomes an ordinary root-filesystem backup directory.

The UUID resolves through `/dev/disk/by-uuid`; the configured physical SMART
`/dev/disk/by-id/` alias must resolve to that filesystem's parent. Kernel backing
devices are compared with the OS, registered sources and every guarded data/parity
path before changing power or mount state. Unavailable or ambiguous protection
identity refuses the action. The code never guesses a `/dev/sdX` name or discovers
an arbitrary replacement disk.

After copying or the separately scheduled Monday verification (or a frozen legacy
combined plan), the worker collects final SMART and
saves host-local and USB-side reports while the disk is active. The coordinator
reaps the worker, flushes responsive storage, checks users with `fuser`, performs a
**normal** unmount and requests standby. No filesystem read, capacity query or
report write follows standby; only the explicit non-waking power-mode query may
follow it. The coordinator then performs its existing production health checks
and restores original app states before final media reporting.

Busy filesystems remain mounted. Failed flushes, uncertain identity or known
unresponsive I/O defer standby with an operator warning. No forced/lazy unmount,
ATA deep sleep, USB reset/removal, filesystem repair or power cycling exists.
A failed standby request does **not** invalidate an otherwise successful backup
or keep apps stopped unnecessarily. Production health or a possibly live writer
still retains the maintenance hold.

External commands inherit the backup/array locks. If a process is blocked inside
kernel I/O, timeout or coordinator death cannot certify that it stopped or release
exclusion while that command still exists. Do not bypass busy locks or clear
journals to make another operation start. Root administrators and raw SnapRAID
commands outside the guarded entry points still require coordination.

## Configuration

Add `power_management` inside the existing flat `media_backup` object in private
`/etc/torrent-guard-maintenance.json`. This is the single configuration source.
The power defaults below apply to newly prepared sessions. Existing active
sessions with older frozen configurations retain their previous behavior.

```json
{
  "power_management": {
    "enabled": true,
    "unmount_after_use": true,
    "mount_before_use": true,
    "standby_after_backup": true,
    "standby_after_verification": true,
    "standby_after_failure": true,
    "enforce_idle_standby": true,
    "standby_timeout_minutes": 30,
    "daily_smart_allow_wake": false,
    "backup_allow_wake": true,
    "verification_allow_wake": true,
    "manual_smart_allow_wake": true,
    "method": "smartctl",
    "spinup_seconds": 30,
    "command_timeout_seconds": 30
  },
  "monthly_verification": {
    "enabled": true,
    "full_checksums": false
  }
}
```

Retain all existing source registrations, USB UUID/mountpoint and these existing
fields alongside the new sections:

- `smart_device`: verified physical whole-disk `/dev/disk/by-id/` alias.
- `smart_device_type`: explicit bridge type, such as `sat` for the supplied enclosure.

The default standby method sends `smartctl -s standby,now -d TYPE DEVICE`.
After each standby request, hold the existing locks, wait **10 seconds**, then
query power state using the explicit non-waking SMART command. Confirmed standby
ends the sequence immediately. A confirmed active/idle result permits another
request, up to **three total requests**, including a ten-second wait and final
verification after the third. Revalidate the registered identity, production-disk
exclusions and unmounted state before every retry. Unknown/disconnected readings,
a remount or an unsupported command stop retries; never escalate methods or
force an unmount. Three confirmed active results report failed standby without
invalidating a successful backup or blocking safe production restoration.

Explicit alternatives are `method: "hdparm"` (`hdparm -y DEVICE`) and
`method: "sg_start"` (`sg_start --stop DEVICE`). There is no automatic cascade
through alternative methods. Capability refusals are remembered; explicit
compatibility testing can retry after a driver, tool or configuration correction.

The inactivity timer is programmed while the disk is awake. Thirty minutes maps
to ATA timer value 241; supported configuration values are 0–20 minutes, or
multiples of 30 up to 330 minutes. Zero disables the timer. Firmware may interpret
or reject timer settings; configured does not mean independently read back.
The explicit normal unmount/standby sequence remains the main shutdown policy.
If automatic unmount is disabled, automatic standby refuses a still-mounted disk.
An explicit manual standby command still performs the safe unmount checks.

## Monthly verification

The first successful scheduled Thursday backup of each month saves its inventory
and reserves the following Monday for verification, after Monday's SnapRAID work.
Monday has a separate USB power cycle and verification-only worker. It compares
saved backup sizes/timestamps (or optional Thursday checksum references), so later
library changes do not invalidate it. See [monthly scheduling](media-backup.md#monthly-verification-on-the-following-monday).

The original backup date determines the verification month and due Monday,
including cross-month slots. Plans and inventory IDs persist through restarts and
overruns. A failed/missed backup waits for the next successful scheduled backup;
a missed Monday does not run late. A failed verification requires review/explicit
retry. `backup-retry` keeps that failed verification's operation and inventory;
`backup-verify` remains a separate manual comparison to current sources.

Default `full_checksums: false` checks sizes/timestamps, not byte contents or
complete decoding. `full_checksums: true` collects Thursday references and hashes
the USB on Monday, which can take many hours. Actual backup coverage and TV
capacity omissions remain separate from verification of the saved inventory.
Already active sessions and explicit `weekday: "after_backup"` retain the old
first-week combined worker/power cycle and current-source verification behavior.

## Non-waking daily SMART

The daily 07:00 Eastern check does not wake the disk by default. Power queries
use an explicit device type and `smartctl -n standby,3,5`; standby must have
explicit structured power-mode evidence. Exit code 2 alone is a query/open error,
not proof of sleep. The full SMART query also uses no-check flags, closing the
race where an active disk enters standby between the probe and measurement.
Unsupported power detection aborts before a full query instead of falling through
into a potentially waking read.

A sleeping result is normal and sends no daily sleep notification. It does not
replace `last-health.json`, advance accepted SMART baselines or invent zero
counters/temperatures. The most recent successful measurement and timestamp stay
available as historical data. A disconnected device, query error or unsupported
bridge remains distinct from standby. A changed monitoring limitation warns once;
known unsupported probing is not repeated until explicit compatibility testing.

An explicit manual diagnostic can wake the disk. It need not mount the filesystem
and does not start a backup. If left awake after diagnostics, the configured
inactivity timer or an explicit `backup-standby` can return it to standby.
The existing production-array SMART and continuous array watcher remain separate.

The argument semantics follow the upstream [smartctl manual](https://github.com/smartmontools/smartmontools/blob/main/src/smartctl.8.in),
including the separate no-check statuses, explicit-device advice and ATA timer
encoding. A USB bridge may still behave differently; hardware compatibility must
be established on the actual enclosure.

## Installation, migration and compatibility

Upgrade the media host first and OMV second using a current reviewed checkout, outside
maintenance. See the [main backup guide](media-backup.md#upgrade-both-hosts).
The master OMV installer installs missing disk utilities through Debian's package
manager: smartmontools, util-linux/mount and psmisc, plus hdparm or sg3-utils only
when that alternative is configured. Other prerequisites retain their existing
checks. Legacy maintenance-only installers remain non-overwriting/verify-only.
Installation does not execute wake, mount, unmount or standby commands.

Migration preserves the registered layout, data, fstab, SMART history and all
identities. It does not automatically unmount or spin down a mounted disk.
After migration, confirm the persistent alias and explicit type, review the
existing OMV fstab entry and perform the following **explicit** compatibility test:

```bash
sudo /usr/local/sbin/media-maintenance backup-power-status
sudo /usr/local/sbin/media-maintenance backup-unmount
sudo /usr/local/sbin/media-maintenance backup-power-test --confirm
```

The test requires the disk already unmounted, refuses active maintenance/backup/
verification, exercises wake → registered mount → SMART → normal unmount → standby,
and requires non-waking standby verification. It does not copy/delete media or
create test files on USB. If a mounted disk is busy, stop and identify the user;
never force it off. An unverified result preserves the limitation for review.
No hardware compatibility command is run automatically during installation.

## Manual commands

Run on **OMV**. Status reads cached state without touching hardware. Mutating
commands acquire maintenance, standalone-backup and array-writer exclusion;
manual SMART is serialized with backup monitoring. Daily checks defer to an
active backup/verification monitor.

```bash
sudo /usr/local/sbin/media-maintenance backup-power-status
sudo /usr/local/sbin/media-maintenance backup-wake
sudo /usr/local/sbin/media-maintenance backup-mount
sudo /usr/local/sbin/media-maintenance backup-unmount
sudo /usr/local/sbin/media-maintenance backup-standby
sudo /usr/local/sbin/media-maintenance backup-health-no-wake
sudo /usr/local/sbin/media-maintenance backup-health --allow-wake
sudo /usr/local/sbin/media-maintenance backup-verify
sudo /usr/local/sbin/media-maintenance backup-verify --full
```

Manual verification uses the managed wake/mount/SMART/verify/report/unmount/standby
lifecycle and a supervised worker. It does not repeat a backup or change its result.
Verification reads media; it can update its own reports and power state. Preview
remains an inventory-only command requiring an already mounted disk: explicitly
mount first and return it to standby afterward when reviewing outside maintenance.

## Dashboard, reporting and recovery

The existing navy/cyan panel adds last-observed connection, mount and power state,
policy enablement, standby result/errors, last verified standby/wake, latest
successful SMART timestamp/temperature, backup peak temperature and monthly
verification outcome. Sleeping-disk temperatures are clearly historical.
No browser request initiates a device query, mount, read or wake; all values are
host-persisted observations and may be stale between scheduled/explicit checks.

Routine final media notifications omit wake, mount, unmount and standby commentary.
The dashboard shows the cached power/mount state and timestamps. Serious storage
errors still alert immediately. Power-only failures produce a warning and
preserve a successful backup result. Full logs/reports and private capability
state remain under `/var/lib/torrent-guard-media-backup/`; never expose them as
unrestricted root API data or delete baselines to reset power capability history.

For a worker interrupted by host/coordinator failure, use the existing backup
recovery workflow first. A busy inherited lock means a command may still exist;
standby is withheld. Once workers/commands are gone and production safety permits
restoration, explicit power commands can finish a deferred USB lifecycle. An
interrupted manual verification likewise retains lock exclusion until its worker
ends; do not force-unmount to recover it.

If durable worker-exit and report evidence confirm a successful backup before
interruption during power cleanup, recovery preserves that success and marks
power cleanup unverified. Inspect cached power status before explicitly completing
the deferred lifecycle; recovery never guesses that standby succeeded.

Automated tests use synthetic devices, SMART JSON and mount/command responses,
plus real fork/lock inheritance. They do not establish standby support, spin-up
time, USB bridge behavior or XFS unmount reliability on real hardware. Validate
these explicitly before relying on unattended power management.

## Separate monthly Monday cycle

Monthly verification defaults to the Monday after the first successful scheduled
Thursday backup, after Monday's SnapRAID jobs. It uses `verification_allow_wake`
and `standby_after_verification` rather than backup-specific power flags. Both
cycles retain the same identity, exclusion, worker-exit, normal-unmount and bounded
standby-retry checks. The Thursday inventory is host-local; status publication
cannot wake USB or read the inventory. See [monthly scheduling and saved inventory](media-backup.md#monthly-verification-on-the-following-monday).

## Standby watch outside backup jobs (4.9)

The independent once-per-minute `backup-observe` cron job runs the standby
watch whenever the backup and its power management are enabled. Its local
work continues with the dashboard closed and the media host offline. Set
`power_management.enforce_idle_standby` to false to opt out and retain
visible-tab power telemetry. The watch reads `/proc/self/mountinfo` and verifies the registered UUID/by-id identity
before running `smartctl -n standby -d TYPE DEVICE`. `DEVICE` is the configured
whole-disk by-id alias, revalidated against the current parent of the registered
USB filesystem on every observation; no host-specific device path is embedded.
For SAT enclosures, the registered `smart_device_type` is `sat`.
There is no autodetection, full SMART read, wake, mount, filesystem scan or fallback.
The plain native power-mode line and matching exit code are required: standby
uses the default status 2; explicit active/idle modes require status 0. Missing,
conflicting or unrecognized output remains unknown.

For confirmed awake disks outside USB maintenance, the watch takes the
maintenance, backup and array locks without waiting. It refuses to act on an
unverified worker, a mounted partition, a device holder, or changing block
I/O counters. An exclusive whole-disk claim protects against a new mount while
standby is requested. Every retry repeats identity, mount and idle checks.
The watch never unmounts a filesystem automatically or tries a different
standby method. A held awake episode is reconsidered on subsequent observations,
with standby attempts for the same episode limited to once every five minutes.
The normal backup and monthly verification lifecycle keeps its existing policy.

The most recent 32 unexpected awake episodes are kept in the private
`/var/lib/torrent-guard-media-backup/idle-watch.json` and shown in **USB wake
history outside backup jobs**. The history distinguishes observed process
holders and block activity from attribution. An initiating process may exit
before the next sample or the enclosure may wake independently. The wake cause
therefore remains unconfirmed. The dashboard shows short process names only,
with no command lines or device paths. The observer records and publishes
holds without sending an alert every minute.

The observer separately retains UI-only last-known power and mount values under
its private lock in `last-known.json`. The cache is bound to registration identity
and uses independent successful timestamps. Raw failed/unknown readings are never
overwritten in the safety journal or used to authorize a power operation. The UI
can show a historical value with an exclamation badge until a new live value is
confirmed; no first value is fabricated.
