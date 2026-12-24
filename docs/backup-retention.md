# Coordinate Trip Tracker cleanup

Use the [Trip Tracker 1.6.0 contract](https://github.com/cosmicc/trip-tracker/blob/v1.6.0/INSTALL.md#storage-coordinator-contract).
This optional integration leaves backup creation, coverage, schedules and repair limits
unchanged. Only enrolled automatic pruning and Media Manager guarded work participate.
Never run raw SnapRAID alongside it.

## Enroll during an idle window

1. Set `AUTOMATIC_BACKUP_RETENTION=paused` on all Trip Tracker replicas, redeploy,
   check Diagnostics and monitor free space. The default standard mode ignores locks.
2. Follow [INSTALL](../INSTALL.md) on the media host first, then OMV. Check
   `sudo media-maintenance status` for a completed inactive OMV journal. Keep
   existing holds intact. Use standard paths and the one-minute tick.
3. Run once on OMV. This creates a stable guard and pins its device and inode.
   Either component alone blocks guarded maintenance. Investigate partial setup
   before the next job. Never rotate, truncate or replace a registered guard.

```bash
sudo python3 - <<'ENROLL'
import os
from pathlib import Path
directory = Path("/var/lib/media-manager-retention")
pin = Path("/etc/media-manager-retention.conf")
if os.path.lexists(pin) or os.path.lexists(directory):
    raise SystemExit("Review existing enrollment first")
os.umask(0o077)
directory.mkdir()
directory.chmod(0o755)
guard = directory / "guard"
with guard.open("xb") as stream:
    stream.write(b"held\n")
    stream.flush()
    os.fsync(stream.fileno())
guard.chmod(0o644)
info = guard.stat()
with pin.open("x") as stream:
    stream.write(f"{info.st_dev}:{info.st_ino}\n")
    stream.flush()
    os.fsync(stream.fileno())
ENROLL
sudo stat -c '%a %u %d:%i' /var/lib/media-manager-retention/guard
sudo cat /etc/media-manager-retention.conf
cat /var/lib/media-manager-retention/guard
```

Expect mode 644, UID 0 and matching identifiers. Only export the dedicated
guard directory read-only to trusted app nodes. Keep it outside SnapRAID.
Never share the registration, journal, host locks or management directories.
No network access is created automatically. Require synchronized clocks and
coherent Linux locking. Avoid local-only locks, cached copies or replicas.

## Check both directions before deployment

Use a disposable root-owned 0644 probe file in a separate test directory
on the same filesystem with identical export and mount options. Substitute
the real probe paths below. Never test contention against the live guard.

On OMV hold both locks for 30 seconds.

```bash
sudo python3 - /path/to/probe <<'PROBE'
import fcntl, sys, time
with open(sys.argv[1], "r+b") as stream:
    for lock in (fcntl.flock, fcntl.lockf):
        lock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("Locked", flush=True)
    time.sleep(30)
PROBE
```

On each eligible client run `flock -sn /mnt/test/probe true` followed by
`echo $?`. Expect exit 1 during exclusion and 0 after release. Reverse the
test with `flock -sn /mnt/test/probe sleep 30` on the client. The OMV command
must report lock contention before printing Locked and succeed after release.
Other errors do not prove contention. Test visibility of fresh writes and
restart recovery on staging. If locks can be lost, keep pruning paused.

## Activate and verify

Mount the public directory read-only in every Trip Tracker app task, for example
`/mnt/backup-coordination:/run/trip-tracker-retention:ro`. Read the guard as
the app UID. Review expired files and save any needed copies before switching
to `AUTOMATIC_BACKUP_RETENTION=coordinated`. Observe one full scheduled cycle.

The coordinator drains readers for up to five seconds, then syncs `held` under
both locks before starting a session. Failure prevents entry. The journal lock
and active state prevent renewal. Native guarded commands retain exclusion
until exit. After the 60-second completion grace an idle tick takes shared
native and array locks, checks the journal, wrappers, integrity records,
sync intent and process absence, then issues `idle <Unix seconds>` with a
final LF. A failed check prevents renewal. Missing, stale (120 seconds),
future or malformed approval defers cleanup. Check Diagnostics for continued
backup creation during maintenance and normal retention on the next successful
approved backup.

## Recovery and rollback

Check free space, task settings, clock, mount identity, journal and cron
errors. Missing native locks after reboot may defer renewal until the next
guarded run. If identity changes, pause consumers and verify the original
storage independently. Never remove locks or manually write idle.

Before downgrading, pause cleanup on all replicas, wait for maintenance to end,
remove consumer mounts and withdraw the share through normal change control.
Preserve registration, guard and journals. Restore both hosts from the prior
verified release following [INSTALL](../INSTALL.md). No schema changes are
needed. Older helpers cannot issue approval. Keep cleanup paused until retested.
