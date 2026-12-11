# Array pre-sync protection and SMART health

These checks run on **OMV**, outside the Guard container. Guard receives no raw
block devices, SMART access, Docker socket or SSH credentials. Upgrade both host
helpers using the [normal installers](../INSTALL.md), outside active maintenance.
OMV additionally needs Bash and `smartmontools` (`/usr/sbin/smartctl`); install a
missing package through your normal OMV/Debian administration before rerunning
setup. The installer does not install packages or run sync/scrub during setup.

Continuous checks run separately every 60 seconds, including while sync/scrub
is paused. See [array accessibility monitoring](array-monitoring.md) for outage
and recovery alerts, independent scheduling, deadlines and private state.

## Before sync

After the Docker host acknowledges that Sonarr/Radarr are stopped and NFS writes
are flushed, the bundled engine checks mount/UUID identity, filesystem type,
configuration, nonempty content/parity metadata, exclusions, free log space and
saved parity state. One status/diff gate and the actual sync share the same
continuously locked transaction; no preliminary duplicate status/diff is needed.
Missing/wrong disks, invalid/incomplete reports, timeouts and failed checks
withhold sync and scrub. See [registered workflow](guarded-snapraid.md).

The coordinator validates the same bounded structured counts/limits as the
standalone `check-sync` command. Normal diff differences are never confused with
errors or permission to sync; a matching successful gate is required. The engine
and SMART/coverage discovery use the registered SnapRAID configuration. A
conflicting explicit `snapraid_config` setting blocks the gate. Legacy scripts
not yet migrated retain their existing separate read-only coordinator gate.

The v4.13 bundled engine reports added and moved files without applying a count
cap. The 100-file removal cap applies to new and existing registrations. For
updated, copied, restored and relocated files, existing registrations use their
saved values.

| Change | Maximum for a fresh registration |
|---|---:|
| Removed | 100 |
| Updated | 100 |
| Copied | 250 |
| Restored | 50 |
| Relocated | 250 |

The percentage rule defaults to blocking when **removed + updated reaches 5%** of the
existing protected file count. The denominator is equal + removed + updated +
moved + restored + relocated. Added and copied files are excluded from this denominator.
For example, 50 removals out of 1,000 existing files trigger the 5% block
even though the count is within the 100-file removal cap. Use the [bundled workflow upgrade](guarded-snapraid.md)
to apply the new policy to a host still running a legacy shell script.

Passing checks add equal/added/removed/updated/moved/copied/restored/relocated
counts to the sync-start Pushover message. A blocked check sends **CRITICAL:
SnapRAID sync/scrub BLOCKED**, its safe reason and counts instead of sync-start.
When an earlier mount/status check prevents a diff, counts say unavailable.
Raw script output, UUID mount paths and arbitrary exception text stay on OMV.

A block is saved as a failed sync phase and requires explicit review/retry.
The bundled sync rechecks its thresholds and mount identities at the final write
boundary while retaining the gate's locks. A previous invocation's report is
never authorization. Legacy scripts repeat their separate gate before parity
writes until upgraded. Other clients/writers still require their
own coordination. Diff checks timestamps, size and inode metadata, so changes
that preserve that metadata can escape this tripwire. See the
[SnapRAID diff documentation](https://www.snapraid.it/manual#diff).

## Installer treatment of the shared script

The master OMV installer provides all three guarded wrappers and their shared
engine. It registers fresh initialized arrays and migrates the exact recognized
legacy workflow into root-owned private settings, preserving UUIDs, mount paths,
exclusions, absolute/percentage limits and scrub policy. Existing scripts are
archived by hash before replacement; unrecognized code requires review.

The retained `scripts/guarded_adapter.py` handles recognition of the historical
additive gate/lock blocks. It remains tested for older/manual workflows; master
setup now installs the complete [registered workflow](guarded-snapraid.md).
Legacy maintenance-only installers remain verify-only and cannot migrate it.

## After sync/scrub

After all planned jobs finish, OMV checks SMART before asking the Docker host to
restore apps. A script that exits unsuccessfully also triggers a health report;
its original failure and hold remain intact. An unlaunched or interrupted job is
never treated as finished just to start extra diagnostics.

The collector checks guarded mount/UUID preflight, reads **SnapRAID `devices`**,
and runs `smartctl -a -j` once for each physical array disk, including parity.
It never scans unrelated system disks or starts/enables SMART self-tests. Logical
array names are kept separate from current device names: a logical `data5` may
map to `/dev/sdf`. Device type/major/minor are checked before and after reading;
ambiguous mappings, duplicate identities and unverified device changes fail
closed. A final guarded mount/UUID preflight confirms array availability.

SMART reports show the array role, physical device, serial suffix, temperature,
power-on hours, and supported counters: reallocated, pending, offline
uncorrectable, interface CRC, SAS media errors, or NVMe media/endurance metrics.
Unsupported fields show **n/a**, never zero. ATA vendor-specific raw read/seek
error rates are not interpreted as sector counts.

Critical indicators include SMART FAILING/current prefail thresholds, pending
or offline-uncorrectable sectors, a latest failed ATA self-test, active NVMe
critical-warning bits, increasing reallocated/media-error counters, and
**temperature at or above 60°C**. Temperatures from 50°C warn. These thermal
limits are operational defaults, not manufacturer-specific failure predictions.
Stable historical reallocated counts and CRC errors warn; CRC increases identify
a possible cable/controller issue rather than automatically declaring the disk
bad. Historical error/self-test log flags are distinguished from current failure.

Readings and deltas since the previous sample are stored for **180 days** in
root-only `/var/lib/torrent-guard-maintenance-array/smart.sqlite3`. Identity is
based on protocol and serial, so a device-name change keeps its history while a
replacement drive starts separately. Old evidence is retained when counters
reset; a different or unreadable database is never silently reinitialized.
This database is separate from Guard's `/state` and from both maintenance journals.

### Recovery readiness and write exclusion

Cached readiness observations describe the last scheduled checks. The
coordinator's locks and remote container stop acknowledgements cover enrolled
operations and applications. A repair fence can instead verify that every
write-capable client is stopped, flush its pending writes, and prevent those
clients from restarting through verification. This requires an exhaustive writer
inventory and no independent writable access to the NFS or SMB/CIFS exports.
When that boundary cannot be verified, leave repair withheld.

A targeted check can return a nonzero status for recoverable corruption.
Validate the installed build's structured results before interpreting that exit.
Upstream 12.3 and 15.2 differ in their error tags and summaries. An unidentified
`vnone` executable alone does not establish which parser applies.
The OMV Extras AMD64 `snapraid_12.3-1` package also reports `vnone`.
Its verified executable digest identifies the tested 12.3 dialect.
The three-app hold check verifies the saved Sonarr, Radarr and Lidarr container
identities, confirms each is stopped with restarts disabled, and flushes pending
client writes. A site using this boundary must keep independent writers out
of the repair window.
For small corruption incidents, validate the full list of marked positions.
Reject duplicate, truncated, inconsistent and oversized lists. A marked position
does not identify the affected disk or prove recoverability.
See the [SnapRAID CLI manual](https://www.snapraid.it/manual.html) and
[structured log reference](https://www.snapraid.it/manual-log).

### Enable guarded automatic repair

Update both host helpers, with the media host first. Enroll Lidarr alongside
Sonarr and Radarr. For a site where these are the **only** array writers during
maintenance, update the existing root-owned OMV coordinator configuration
using `sudoedit /etc/torrent-guard-maintenance.json`. Merge these keys into the
existing JSON, keeping the other settings and credentials:

```json
{
  "automatic_snapraid_repair": true,
  "snapraid_repair_exclusive_writers": true
}
```

`automatic_snapraid_repair` defaults to true. The exclusive-writer declaration
defaults to false and requires explicit site enrollment. Set either key to
false to withhold automatic writes. The normal guarded corruption checks and
existing incident holds still apply. Enabling the settings does not start a
job. The next eligible maintenance session verifies the three-app hold.

Repair currently supports the tested OMV Extras AMD64 `snapraid_12.3-1` binary
digest. An upgrade or replacement binary requires its own validation. The
workflow permits one to five distinct bad positions on one registered disk, with
no repeated disk or position in the prior 30 days and no split parity. The
synchronized 12.3 status, clean diff, stable ATA SMART history, clean kernel
storage observations, protected metadata copies, and complete targeted check
must all agree. Missing kernel evidence, ambiguous scope, unhealthy disks and
interrupted sync require review. A single fresh, precisely attributed read EIO
may receive one diagnostic bad-block reread under the same gates. Recurring I/O
holds. If a reread clears the marks without a fix, Pushover reports that result
and maintenance stays paused for review.

The guarded coordinator writes an attempt reservation and runs `-e fix` once.
It requires matching per-position repair results, a successful `-p bad scrub`,
a fresh clean status and diff, and fresh device and health checks. The logs and
recovery metadata are private under
`/var/lib/torrent-guard-maintenance-array/repair-<incident-id>/`. The same
directory contains the `integrity.json` ledger and `integrity-sync.json` intent.
Preserve these across upgrades, rollback and uninstall. Maintenance stays held
for manual intervention if the fix is skipped, fails, or leaves errors. This
includes damage above the cap, unrecoverable damage and incomplete verification.
Pushover reports the detected scope and whether the fix ran and passed verification.
When rollback requires older helpers that do not read the
ledger, pause scheduled jobs until the incident has been resolved.

After manual recovery, use an active maintenance hold and run this on OMV:

```bash
sudo /usr/local/sbin/media-maintenance resolve-integrity --confirm-jobs-stopped
sudo /usr/local/sbin/media-maintenance retry --confirm-jobs-stopped
```

Resolution requires worker exit, the held apps, fresh production health,
synchronized parity status, and a clean diff. It acknowledges the incident after
those checks and retains its history. It performs no fix, sync or restoration.
Cancellation never erases an integrity hold. Retrying a reserved or interrupted
repair cannot repeat the fix.

Pushover lists per-drive values only for disks with warnings or critical issues,
and retains incomplete-check diagnostics. When all disks are healthy, it reports
“All disks passed SMART tests.” Full readings remain in private SMART history.
Reports split into numbered messages if needed for the size limit.
**CRITICAL DISK HEALTH: maintenance HELD**
uses high priority (1), as do blocked pre-sync checks and incomplete required
health diagnostics; high priority can bypass Pushover quiet hours. Ordinary
SMART reports and existing routine notifications use normal priority. Incomplete
health is labeled separately and never claims a disk is failing or healthy.

Critical **or incomplete** required health checks keep Sonarr/Radarr stopped and
persist a review hold. Subsequent cron ticks do not repeat the checks or flood
notifications. Pushover delivery failures never bypass a gate/hold or prevent
otherwise authorized restoration. Healthy/warning-only reports permit restoration
only if the jobs also succeeded. SMART indicators cannot guarantee future disk
survival or certify file contents.

## Recovery and configuration

On OMV, inspect the private state without running work:

```bash
sudo /usr/local/sbin/media-maintenance status
```

Fix the underlying problem and verify no SnapRAID/guarded jobs remain running.
Then explicitly authorize recovery:

```bash
sudo /usr/local/sbin/media-maintenance retry --confirm-jobs-stopped
```

A blocked pre-sync attempt reruns the gate. A SMART hold after completed jobs
rechecks health without repeating sync or scrub. If a job actually failed, only
its failed phase is retried. A still-critical/unreadable health check keeps the
hold. Do not clear journals or remove history to bypass a check. Installer upgrades
remain refused until maintenance has safely finished.

Optional top-level settings in `/etc/torrent-guard-maintenance.json` are:

| Setting | Default | Allowed integers |
|---|---:|---|
| `diff_max_changed_percent` | 5 | 1–100 |
| `pre_sync_timeout_seconds` | 900 | 30–7200 |
| `smart_timeout_seconds` | 30 per drive | 5–120 |

The percentage is frozen per session and passed to both the read-only gate and
actual guarded sync. Standalone/manual guarded sync defaults to 5% unless its
explicit environment sets `MEDIA_MANAGER_DIFF_MAX_PERCENT`. SMART collection also
has an overall five-minute budget; command/output timeouts remain incomplete
rather than becoming healthy evidence. A failed-read timeout kills its read-only
process group; ordinary authorized sync/scrub jobs retain their original run-to-
completion/review behavior.

The installed `/usr/local/sbin/media-maintenance` and adjacent
`torrent_guard_array.py` form one helper bundle. Upgrade both hosts through the
master installers. Existing active sessions keep their saved plan; these new
checks begin in the first new session after upgrade. Uninstall removes recognized
helper code, but preserves SMART history, original-script backups and the shared
guarded script, including its stronger percentage guard. Original scripts are
never automatically rolled back. Inspect/export those retained records before
any separately authorized manual removal or restoration.

## Separate USB backup health

The [weekly media backup](media-backup.md) has independent USB SMART, thermal
protection and a 07:00 Eastern health check. USB incidents do not authorize or
block production sync/scrub by themselves. Production array/source uncertainty
still retains maintenance holds. Do not add the backup disk to array inventory
or let USB baseline acknowledgement clear production SMART history.

The bundled workflow and recognized legacy adapter use shared `flock` exclusion
for sync/scrub at `/var/lib/torrent-guard-maintenance-array/media-array.lock`.
The root-owned parent is verified before opening it. SnapRAID and USB children
inherit their exclusion locks until exit. Metadata-only observers remain
independent; standalone `check-sync` takes writer exclusion so its gate cannot
overlap a USB transfer. Direct raw SnapRAID commands still require operator
coordination. Uninstall removes exact bundled commands but preserves registration,
archived originals, array locks and SMART history; original legacy scripts that
were not migrated remain untouched.

## Cancellation health checks (v4.7)

Cancellation retains native/array/backup exclusion through restoration.
`check_smart_health` may receive the trusted in-process `Workflow.preflight`
callback and inherited descriptors: it executes the same pre/post mount gates,
physical device checks and SMART history rules without recursively locking the
standalone wrapper. The default standalone preflight behavior is unchanged.
Only fresh complete healthy production observations permit cancellation restoration;
parity needing a later sync alone is not a production drive-health failure.
