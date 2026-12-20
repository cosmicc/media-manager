# SnapRAID maintenance across two servers

media-manager v2.1 supports **OMV on a separate server from Docker**. Sonarr,
Radarr and Guard run on the Docker host and access OMV media shares over NFS.
Downloads are outside SnapRAID, so qBittorrent can continue downloading.

- **OMV coordinator:** schedules and runs the bundled registered SnapRAID workflow.
- **Docker-host agent:** accepts restricted SSH requests from OMV, stops/restores
  `sonarr`, `radarr` and optionally enrolled `lidarr`, flushes pending NFS writes and publishes Guard status.
- **Guard container:** reads its local maintenance marker and suspends torrent
  processing. It receives neither SSH credentials nor Docker socket access.

The SSH host address is operator configuration, never a production default.

## Schedule

- Local Eastern time (`America/New_York`), following EST/EDT automatically.
- At 02:00 daily, save original container identities, running states and restart
  policies, disable automatic restarts, stop all enrolled apps and verify they stopped.
- At or after 02:01, authorize the read-only array/diff gate and then run
  `/usr/local/sbin/snapraid-guarded-sync` on **OMV**, with
  no arguments, only after the Docker host confirms the hold and flushes NFS writes.
- On Mondays, run `/usr/local/sbin/snapraid-guarded-scrub` on **OMV** immediately
  after the daily sync succeeds, in the same coordinator invocation. Keep all enrolled
  apps stopped throughout sync and scrub, with fresh remote hold/NFS-flush
  confirmation before each script. There is no separate scrub start time.
- Automatic catch-up can add one scrub after a successful sync on other days,
  using the coverage rules below. Keep all enrolled apps stopped through every planned job.
- Collect array SMART health before restoration; critical/incomplete results
  latch an operator-review hold. See [array protection and SMART](array-safety.md).
- Restore original policies and start only previously running apps after the
  planned work and required health checks. A [scrub cancelled for ordinary
  changes](#files-changed-after-sync) can finish this way. Keep Media Manager suspended for **60 seconds
  after the apps are confirmed running**, then resume its download checker and
  file processing. 06:00 is an expected end time, never a forced restart deadline.

The coordinator catches up missed ticks during 02:00–06:00, including the spring
DST jump. An active session continues through overruns and across dates. It does
not start a wholly missed new session after 06:00. The saved start date determines
whether scrub is part of the session: a Monday sync finishing Tuesday still runs
its scrub immediately afterward. Failed/interrupted jobs hold maintenance for
operator review; completed sync is preserved when retrying a failed scrub.

The guarded scripts must run synchronously and return zero only after work has
finished. They must not background SnapRAID and exit early. Keep their existing
thresholds/checks; both scripts must be executable, root-owned regular files
without group/other write permission. SSH failure or invalid acknowledgements
withhold SnapRAID execution. Lost finish acknowledgements are retried without
re-running completed jobs or stopping already restored apps again.

Other NFS/SMB clients, library writers, automatic image updaters and administrative
Docker commands require separate coordination. This controls registered media apps,
not every NFS client. Guard state and download storage must remain outside the
protected array. Keep updates/recreation outside active maintenance.

## Pausing scheduled routines

For array maintenance such as mergerfs rebalancing, disable **media-manager
coordinated SnapRAID maintenance** in OMV Scheduled Jobs and apply the change.
This prevents future coordinator launches; it does not stop an already running
job. Before touching the array, confirm the coordinator is inactive with
`sudo /usr/local/sbin/media-maintenance status` and verify no sync/scrub
or guarded job is running. Let active maintenance finish; preserve both journals.
Leave the old direct guarded-script jobs disabled. Re-enable only the coordinator
when ready; during 02:00–06:00 Eastern it may catch up immediately. The master
OMV installer enables this job, so do not run setup merely to pause it.

The independent [array drive watcher](array-monitoring.md) stays active every
60 seconds while this job is disabled and throughout long maintenance jobs.
Its dedicated `/etc/cron.d/torrent-guard-array-watch` is separate from OMV's
generated coordinator schedule. It alerts without controlling jobs or apps.

## Files changed after sync

Starting with v5.1, OMV can cancel a weekly or catch-up scrub **before it
starts** if a successful sync is followed by a valid diff showing only ordinary
file changes. This applies to additions, moves, copies, relocations, restores,
updates and removals. The [registered limits](guarded-snapraid.md) still apply,
including at most 100 removals and a combined removal/update percentage strictly
below the configured threshold.

The dashboard shows **Cancelled** for scrub. The OMV journal keeps the
successful sync, the cancelled scrub and the validated counts under
`scrub_deferred`. There is no scrub time or new successful scrub date.
Pushover reports the reason and counts after restoration is confirmed.

OMV runs only USB backup or verification already in the saved plan, with the
usual health checks. It restores the original app states and restart policies
and observes the normal startup grace. The changes wait for the next scheduled
sync. There is no immediate retry or extra backup. Weekly and catch-up scrub
scheduling continue normally, even after a coordinator restart.

Failed sync, unsynchronized parity, invalid or ambiguous diff results, exceeded
thresholds, actual scrub errors and other safety holds still require the usual
checks and recovery. Standalone scrub commands still refuse a dirty diff.
An upgrade does not release an existing hold.

## Automatic scrub catch-up

Scrub scheduling is fully automatic, with Monday as the weekly baseline. After
successful daily sync, a fresh complete healthy `snapraid status` report drives
these defaults:

- **Above 20% unscrubbed:** start daily catch-up, including a scrub in this session.
- **At 5% or less:** end catch-up and return to weekly Monday scrubs.
- **Between those thresholds:** retain the saved mode across restarts and days.

There is no manual daily/weekly selector. OMV's existing private configuration
optionally accepts top-level `scrub_catchup_start_percent` and
`scrub_catchup_stop_percent`, defaulting to 20 and 5. Both must be integers with
`0 <= stop < start <= 100`. Invalid settings refuse coordinator startup so the
operator can correct them. Thresholds are frozen per session; edits take effect
for the next session. `snapraid_config` must identify the same array used by
the guarded scripts. Changing its configured path resets the saved mode before
fresh coverage is evaluated.

Only a successful, fully captured status report (at most 64 KiB) containing one
unambiguous unscrubbed percentage, no sync in progress and no detected errors
can drive the policy. The supported full-array-scrubbed message counts as zero.
A partial/timed-out, oversized, nonzero, unhealthy or unrecognized report retains
the saved mode, skips extra catch-up authorization for that session and warns
once per incident. The normal Monday scrub remains planned and is still subject
to its own guarded preflight. Recovery clears the status incident. Coverage is
checked even when Pushover is disabled; notifications reuse the fresh report.
Failure paths discard the earlier cache so failure alerts collect fresh status.

At most one scrub runs in a daily session, following successful sync with fresh
remote stop/NFS-flush acknowledgement. The coordinator and installed
`/usr/local/sbin/snapraid-guarded-scrub` command use the same bundled engine.
The session start date determines which scrub runs, even on a retry or overrun.

- Monday keeps the registered oldest-first rotation (normally `-p 8 -o 10`),
  including when catch-up is active. Standalone scrubs keep that plan too.
- On other days, the bundled coordinator runs an extra scrub with
  [SnapRAID's `-p new` plan](https://www.snapraid.it/manual). It checks all
  positions still awaiting verification since sync, without an age cutoff.
  A large backlog can extend the first maintenance window. A new sync can
  add more positions on the following day.

The [guarded workflow](guarded-snapraid.md) keeps the same locks, safety checks
and repair rules for both plans. Enrolled apps stay stopped through all planned
work and health checks. No registration edits are needed. Legacy external scripts
keep their existing behavior until migrated by master setup.

After a successful scrub, its verified post-job status records progress and can
end catch-up. The coordinator reuses that same reading during the invocation;
restart recovery collects a fresh reading instead of trusting an old cache.
Three consecutive successful scrubs with reliable readings and no measurable
backlog decrease warn once per incident. A decrease in exact position counts
resets the warning even if the whole percentage stays flat. Without comparable
counts, the coordinator uses the whole percentage. Catch-up stays active until
the stop threshold is met. Missing post-scrub
coverage breaks the no-progress streak without certifying completion. These
warnings never bypass scripts, weaken checks or authorize automatic job retries.
Pushover reports catch-up start, progress and return to weekly in normal
sync/scrub alerts, plus separate unavailable-coverage/no-progress notices after
app restoration. Without keys, operator warnings still appear on OMV.

Catch-up mode and incident counters live in OMV's existing private journal.
Decisions extend the saved job plan atomically, and successful scrub phases
include pending-observation intent. Recovery can finish that observation without
rerunning either job. A lost finish acknowledgement never reopens the hold.
Already active sessions from older releases retain their original job plans;
automation begins with the first new session after both helpers are upgraded.
The existing every-minute coordinator cron entry stays unchanged; do not add
a daily scrub job or re-enable the old direct sync/scrub jobs.

## Read-only Music Manager broker

The optional local broker coordinates guarded reads by an explicitly enrolled
Music Manager service. The normal installer leaves service startup to the operator.
Continue to use the guarded
entry points for all SnapRAID operations. Before enabling any production
reader, verify the installed helper bundle, client subprocess handling,
real mount identity, and guarded maintenance on the target host.

The root coordinator validates the private inactive OMV journal, the
restoration grace interval, and the absence of a known integrity hold.
Readers acquire shared descriptors for the existing guarded SnapRAID and
array/USB locks. The existing coordinator journal lock closes the race
between checking the inactive state and obtaining those guards. During
manual or scheduled array acquisition, exclusive intent stops new readers
while registered readers drain. A drain timeout leaves the existing exclusive
guard unacquired and fails the attempted handoff.

An enrolled writer records a pending resume while acquiring its guard.
After standalone maintenance, the broker starts the 60-second grace on
the first eligible read request that can hold both shared guards. A surviving
child can delay that observation. The record uses a monotonic timestamp tied
to the current boot, so a broker restart retains the deadline and a reboot
requires a new observation. A new enrollment also observes a full grace
interval before granting reads.

The root broker accepts one fixed `read-v1` request over a local
`SOCK_SEQPACKET` socket from the enrolled non-root UID. It sends three
descriptors on success, for the reader count, guarded SnapRAID lock, and
array/USB lock. The receiving worker must retain all three through each read
unit and pass them to every subprocess that can continue the read. Close
descriptors instead of explicitly unlocking them. The cooperating worker
and children share the same open file descriptions, so the guards survive
broker disconnect and parent exit while an admitted child still holds a copy.
[Linux flock lifetime](https://man7.org/linux/man-pages/man2/flock.2.html) ·
[Unix descriptor passing](https://man7.org/linux/man-pages/man7/unix.7.html)

The service entry point is `media-maintenance music-read-broker
--music-reader-user music-manager`. The socket belongs in the root-managed
`/run/media-manager-music-admission` directory. The existing array directory
retains the root-owned intent and reader-count inodes between runs. Leave
these inodes in place. They are coordination records next to the guards.
Before enabling this entry point, test enrollment and drain using disposable
fixtures and schedule a separate controlled host verification.

### Upgrade OMV with an enrolled broker

Upgrade the media host first, then run the OMV installer outside active
maintenance. The idle broker can stay running during the install. Active jobs,
maintenance holds and readers holding the array locks can still prevent setup.
After a successful OMV upgrade, restart the existing service to load the new
helper and check that it is active:

```bash
sudo systemctl restart media-manager-music-admission.service
sudo systemctl is-active media-manager-music-admission.service
```

## Pushover notifications

Run the normal media and OMV installers outside maintenance to upgrade both
helpers. Setup offers optional notifications once on each host; Enter disables
these alerts. Copy the application's **API Token/Key** and **Your User Key** from
your [Pushover dashboard](https://pushover.net). Both are entered with hidden input.
Use the same pair on both hosts:

- Media Docker `.env`: `PUSHOVER_APP_TOKEN` and `PUSHOVER_USER_KEY` (both blank
  disables). Compose passes these variables through its existing `env_file`.
- OMV: a `pushover` object with `app_token` and `user_key` in the existing
  root-owned, mode-0600 `/etc/torrent-guard-maintenance.json`. An empty object
  disables notifications. OMV sends alerts; changing Docker variables alone
  does not reconfigure OMV. No keys are transferred over the maintenance protocol.

When enabled, OMV setup also asks for the SnapRAID configuration file used by
your guarded scripts. Enter its absolute path (often under `/etc/snapraid/` on
OMV), or Enter for SnapRAID's default. The optional top-level `snapraid_config`
setting affects only `/usr/bin/snapraid [-c CONFIG] status`, never job commands.

Sync-only sessions send two alerts: sync starting after confirmed app shutdown,
then sync complete after the Docker host confirms restoration. Sessions with a
weekly or catch-up scrub send a start alert, a transition alert while the apps
stay stopped for the pre-scrub check, and a final outcome after confirmed
restoration. A cancelled scrub reports the post-sync counts.

Bundled scrub completion reports the MB accessed by SnapRAID separately from
newly verified positions. The latter is the decrease in unscrubbed positions
between the same attempt's healthy pre- and post-scrub reports. Alerts show
both counts and percentages to two decimals when the array size agrees and
the counts match SnapRAID's rounded status. Missing or inconsistent counts
fall back to whole percentages when available. Missing transfer totals are
omitted. Reporting never authorizes work or replaces the scheduling thresholds.

Completion/transition messages
include a bounded SnapRAID status summary without the scrub-age chart, starting
at “The oldest block was scrubbed…” when available. Partial/error reports retain
available diagnostics. Notification bodies omit the redundant date/time header;
Pushover already displays delivery time. Sync completion (including the scrub-start
transition) shows `Sync Time: 23min 45sec`; scrub completion also shows, for example,
`Scrub Time: 2hrs 23min`. Each duration uses the largest unit and its next smaller
unit (days/hours, hours/minutes or minutes/seconds), discarding smaller units;
jobs under a minute show seconds alone. Timers cover only the synchronous guarded
script execution, excluding preflight, notification delivery, status collection
and restoration. Successful whole-second timings are saved with job completion
in the existing journal and survive coordinator restarts. An explicit retry
replaces only that job's timing; older completed jobs without timing omit it.
No journal migration or reset is needed.

Apps that were already stopped remain
stopped; completion messages describe restoration of their original states.

Failures also alert, preserving the maintenance hold for review. Alerts show
session/date, job phases, the original script exit code (when recorded), current
Sonarr/Radarr state, the upgrade hold and the safe OMV retry instructions. They
include a bounded SnapRAID status summary. A read-only session-matched status
request checks saved container identities; SSH failure, changed containers or an
older agent yields unknown state. Lost finish acknowledgements may leave apps
running, so an active OMV journal alone is never described as proof of shutdown.
The root failure is stored separately from the changing generic journal detail;
raw script output and exceptions are never sent to Pushover. Old journals cannot
recover an exit code they never recorded. Repeated ticks deduplicate the same
job failure; a failed explicitly authorized retry alerts again. Other changed
failure reasons can also alert again. Routine messages use normal Pushover priority/device settings; blocked
pre-sync and critical/incomplete SMART alerts use high priority (1)
without an added timestamp header. Failure session/date identifiers remain
for recovery. Status output is sent to Pushover, so it may include
array names/details. Its collection is read-only and defaults to a 120-second
limit so larger content files have time to load. Optional top-level
`snapraid_status_timeout_seconds` in OMV's private configuration accepts an
integer from 10 to 600; for example, `"snapraid_status_timeout_seconds": 300`.
Existing configurations automatically use the new default after upgrading the
OMV helper. Invalid values warn and fall back to 120 seconds. This setting
changes only notification status collection, not sync/scrub execution.

Scrub integrity alerts report the detected bad-position count or available error
counts. They distinguish a skipped fix, a failed or interrupted fix, a fix whose
verification failed, and a verified automatic repair. Maintenance stays held for
manual intervention whenever an error remains or recovery cannot be verified.
See the [guarded repair and recovery procedure](array-safety.md#enable-guarded-automatic-repair).

A timeout explicitly reports its limit and retains a bounded partial report.
Missing executable/loader or execution permission failures identify a launch
problem; temporary-output errors identify local storage. Nonzero status exits
retain their exit code and output. Status problems never change maintenance
success, authorize restoration or trigger a retry of sync/scrub. The notification
may wait up to this limit for its status summary; final app restoration happens
before collecting the final completion summary.

Delivery follows the [Pushover HTTPS API](https://pushover.net/api), with a
10-second timeout, verified TLS, no redirects and no secrets in URLs or logs.
Attempts are recorded in the existing session journal before sending, including
failures; they are not retried automatically. This prevents repeated cron alerts
but means a crash or delivery outage can lose an alert. Do not use notifications
as proof of array health; inspect the coordinator and job logs when needed.
Invalid notification credentials disable alerts with a warning at runtime.

For later key changes/enabling/disabling, edit both the private media `.env` and
OMV JSON outside active maintenance (preserve all SSH settings), then rerun the
media installer to recreate Guard. The OMV coordinator reads its configuration
on each cron invocation. Installer reruns preserve existing notification choices.
Rebuilding Guard alone never upgrades either host's maintenance helper.

## Installer behavior and prerequisites

The normal setup is [INSTALL.md](../INSTALL.md): run `sudo ./install.sh` on the
media Docker host first, then on OMV. The executable shell launcher maps the six
exact hostname aliases listed in INSTALL.md case-insensitively. Unknown names
or failed hostname lookups use the shared `INSTALL_HOST_ROLE` guidance and
numbered 1/media, 2/OMV prompt with no default; invalid input retries and EOF
cancels. Non-root invocation prints sudo guidance and exits without elevation.
It execs the existing Python installer with a fixed role, quoted arguments and
its final exit status; `--no-update` passes through. Explicit
`sudo python3 install.py media` / `sudo python3 install.py omv` remain available.
Repeat the same launcher on both hosts for upgrades. Existing checkouts predating
v3.4 need one checkout-owner `git pull --ff-only` to obtain install.sh.
The installer fast-forwards `main` without resetting local edits; archives use their downloaded revision. `--no-update` selects the
current checkout for offline or explicit-revision testing.

Media setup reuses `.env`, existing Guard settings and `/state`, preserves the
standard cleanup overrides, builds Guard, and recreates only Guard. It creates
missing maintenance setup and updates recognized app-owned helper code. It can
migrate the dedicated service home from the manual v2.1 setup to root ownership
and restrict an identical bare service key. A non-PAM `!` password lock is changed
to an unusable `*` password so the forced key can authenticate. No administrator
account, normal SSH configuration or SSH service is changed or restarted.

OMV creates or preserves its dedicated key and pins a console-verified host key.
If the restricted check fails, a one-time administrator SSH/sudo session enrolls
only that public key on the media host. Passwords go directly to SSH/sudo, not
Python or saved configuration. Different existing keys are refused, not rotated.
Subsequent upgrades need no administrator login when restricted access works.
Runtime maintenance ignores normal SSH config, agents and connection sockets.
The one-time administrator session may use normal default identities or a password,
with isolated host pins and multiplexing disabled.

After a session-matched inactive remote check, OMV uses `omv-confdbadm` and
`omv-salt deploy run cron` to disable the exact two direct guarded-script jobs
and create/reuse one root every-minute coordinator job. A new job is created
disabled using OMV’s new-object identifier, then read back with its assigned
UUID before direct jobs are disabled and the coordinator enabled. Unrelated jobs remain
unchanged. Original job definitions are saved in the root-only
`/var/lib/torrent-guard-maintenance/setup.json`; repeat upgrades preserve this
recovery record. Custom wrapped commands and duplicate coordinator jobs require
manual review. A failed deployment can be resumed by rerunning the installer;
verify OMV Scheduled Jobs before leaving an interrupted installation unattended. Failed operations identify
the database read, disabled-job creation, job update or cron deployment stage.
An error may leave partial configuration; the installer does not claim all
settings are unchanged. Repeating setup reuses a verified disabled coordinator.
The new-object behavior follows the [OMV database API](https://github.com/openmediavault/openmediavault/blob/7.x/deb/openmediavault/usr/lib/python3/dist-packages/openmediavault/config/database.py).

Both hosts refuse upgrades during observed maintenance or unresolved lock
contention. Normal OMV setup can [pause library inventory](library.md#installer-pause-and-restart)
after acquiring the setup lock. It reserves the enrolled library worker slot
before taking the journal. After a scan pause, setup allows up to 60 seconds
each for inherited journal locks and outstanding array readers to drain.
The journal excludes new broker admissions during the array wait. The
installer rechecks processes and journal state before replacing helpers.
OMV setup holds the setup lock, maintenance journal, existing watcher lock,
standalone-compatible backup lock, and existing array writer lock, in that order.
The backup lock at `/run/lock/omv-media-backup.lock` is created if absent and
acquired exactly once; it also excludes independent USB SMART checks and legacy
standalone backups. Locks remain held through installation/upgrade and close on
failure. Busy errors identify the lock path where available; wait for the active
operation to finish and rerun. Never delete or replace a lock file to bypass it.
After an automatic checkout update, setup releases its locks before re-executing;
the new process repeats inactivity checks and acquires the locks again. Media-host
setup and uninstall retain their existing-lock-only behavior.
The helper bundle is installed outside Guard; rebuilding the container alone does not
upgrade it. Run both host commands. Required packages, custom Compose layouts,
permissions and recovery details are in the
[installation supplement](../INSTALL_SUPPLEMENT.md#unified-installer-reference).

All interactive setup and uninstall questions show their guidance before asking:
which host/app to use, a command or settings page to locate the value, the exact
copy format and the effect of defaults/choices. This also covers legacy installers.
Passwords and API keys use hidden input. SSH/sudo handle their own authentication;
setup explains which account/password they are asking for before starting them.
The fingerprint prompt prints the media-host console command and asks for only
its SHA256 token; it never offers an unauthenticated scanned token for copying.

## Legacy maintenance-only installers

`scripts/install_maintenance_omv.py` and `scripts/install_maintenance_docker.py`
remain available for advanced/manual setup. They create missing files and verify
existing bytes, modes and modification times without overwriting them. Their
OMV → media → OMV sequence requires manual public-key copying and manual OMV
scheduling; **it is not the recommended installation process**. See the
[manual setup reference](maintenance-manual.md) for account/key/sudo details.
These legacy entry points do not perform application deployment or upgrades.

Guard reads the local agent marker, suspending processing and expected Arr checks
while active. An unreadable/malformed existing marker suspends processing for
safety. The heartbeat remains live. Host controls stop apps even with Guard
`DRY_RUN=true`. Do not run `tick` manually during the window unless ready for
actual stops and SnapRAID work.

## Schedule upgrades

The weekly scrub moved from Sunday at 04:30 to Monday immediately after sync.
The daily sync remains at 02:01 Eastern, with writers stopped from 02:00. Run the
normal master installers on both hosts outside active maintenance to update
both installed helpers. The single every-minute OMV coordinator job stays in
place; no separate scrub job or manual cron-time change is needed.

New sessions follow weekly Monday scheduling plus automatic catch-up. Existing journal job lists remain
intact so an upgrade/recovery preserves already planned and completed work.
A recorded pending scrub follows its successful sync without the old time gap;
completed sessions are not reopened to add or repeat work. Keep both journals.

## Failure and interrupted-job recovery

On **OMV**, inspect journal/job logs without executing work:

```bash
sudo /usr/local/sbin/media-maintenance status
```

Nonzero jobs, lost SSH connectivity, ambiguous/replaced containers and interrupted
processes keep the session active. Both hosts' journals must be preserved.
Restart policies remain disabled until a successful finish acknowledgement.
If the finish response is lost after apps already restarted, retry only confirms
that same completed session; it does not restart jobs or reopen the hold.

An installer message saying maintenance is active or needs recovery means a
host journal is still active; it is not permission to delete the journal, clear
the marker or restart apps manually. On media, inspect the read-only agent state
with `sudo cat /var/lib/torrent-guard-maintenance-agent/state.json`. Matching
session IDs on both hosts confirm which session must recover. An old failed
session retains its original job plan, even across a Monday/date boundary.

The `status` command reports phases and recorded failures; it cannot reconstruct
script errors or exit codes missing from older journals. Inspect the guarded
script's own logs/OMV job output to find the underlying cause. A failed sync may
have made partial progress; a zero process count means it stopped, not that the
underlying issue was fixed.

Fix the underlying problem and verify on OMV that **no SnapRAID or guarded-script
process remains running** using `pgrep -af 'snapraid|snapraid-guarded'`. Only then
authorize a failed/interrupted-job retry:

```bash
sudo /usr/local/sbin/media-maintenance retry --confirm-jobs-stopped
```

The next tick retries only failed/interrupted phases; completed jobs remain
complete. A SMART review hold rechecks diagnostics after explicit retry without
rerunning completed sync/scrub work. SSH failures before job launch recover automatically once connectivity
returns. Once status shows `active: false` on OMV and the media agent journal
also shows `active: false`, rerun `sudo python3 install.py media` on media, then
`sudo python3 install.py omv` on OMV to upgrade/configure notifications. New
notification code cannot alert for a failure on an older, not-yet-upgraded host.
Never delete either journal or rewrite container IDs to bypass safety.

Repository tests use isolated fixtures and temporary files. Disposable Docker
checks validate stop/restore behavior, not your NFS mounts, script internals,
SSH account policy, array configuration or other clients. Validate those on your
hosts before relying on the maintenance guarantee.

## Uninstall or reset maintenance setup

These uninstallers cover both the installers above and the **manual v2.1 steps
1–3**, including partially completed setup. No installer receipt is required.
They remove only dedicated maintenance artifacts, not media-manager itself.

First disable any every-minute coordinator job in **OMV → Scheduled Jobs**.
Finish/recover any active maintenance and verify that Sonarr/Radarr are back in
their intended states. The uninstallers refuse active/inconclusive journals,
running maintenance/SnapRAID processes, busy locks and detected enabled
coordinator cron entries. They never force jobs to stop or restart containers.

Preview on the **media Docker host**:

```bash
sudo python3 scripts/uninstall_maintenance_docker.py --dry-run
```

Then remove that host's setup (one confirmation, or use `--yes`):

```bash
sudo python3 scripts/uninstall_maintenance_docker.py
```

This removes the recognized helper bundle, agent configuration, inactive maintenance marker,
private agent journal/lock directory, dedicated authorized keys, sudo rule,
`guard-maintenance` account/private group, recognized service-home skeleton
files and service mail spool. If a partial manual install used a custom Guard
state path but never created agent configuration, pass
`--guard-state-dir /actual/guard-state`. The script removes only `maintenance.json`
there; Guard's SQLite databases, logs, credentials and media remain intact.

Next preview/remove on **OMV**:

```bash
sudo python3 scripts/uninstall_maintenance_omv.py --dry-run
sudo python3 scripts/uninstall_maintenance_omv.py
```

OMV removal also removes the recognized independent array watcher cron file and
its separate private incident journal/lock; a modified schedule or busy watcher
blocks removal. SMART history and array data remain preserved.

OMV removal includes the recognized helper bundle, connection configuration, dedicated private and
public keys, dedicated host pins, and inactive coordinator journal/lock/setup-receipt directory.
Normal administrator identities, known_hosts, authorized_keys, SSH configuration
and services are preserved on both hosts. Original guarded SnapRAID scripts and
existing direct sync/scrub jobs are preserved. Shared parent directories are
kept. Neither uninstaller changes OMV job configuration automatically. SMART history
and guarded-script backups in `/var/lib/torrent-guard-maintenance-array` and the
enhanced shared script are preserved; see the [array recovery guide](array-safety.md).

Unexpected files in dedicated directories, shared service groups, or a connection
configuration pointing at normal administrator keys stop removal for review.
There is no force-delete override. Repeat uninstalls tolerate already absent
artifacts. After removing setup on **both hosts**, run the master installer on media and then OMV for fresh
configuration and a new OMV key. OMV setup reuses/enables a matching disabled coordinator job.

## Weekly USB media backup

Optional v3.0 [media backup](media-backup.md) extends new daily session plans with
Thursday `media_backup` after sync, optional weekly/catch-up scrub and required
production observations. It does not depend on scrub. Keep writers stopped through
the worker's confirmed termination and final health checks; old active plans stay
unchanged. A USB-only failure records failure but permits original-state restoration
when production storage is freshly healthy. A possibly live worker or uncertain
production storage retains the hold. Manual/retry backups use a new coordinated
hold and leave Thursday independent. See the guide before using generic retry on
a session containing an interrupted USB worker.

The first successful scheduled backup of each month saves a private inventory
and reserves monthly size/timestamp verification for the following Monday, after
its planned SnapRAID jobs and health observations. It has a separate verification-
only worker/app hold and USB wake/mount/unmount/standby cycle; it does not copy or
remove media. Failed/missed backups wait for the next successful scheduled backup.
Existing active plans and explicit `after_backup` mode retain the combined cycle.
See [Monday verification](media-backup.md#monthly-verification-on-the-following-monday). Power-only failures
do not turn a completed backup into failure; pending writers and uncertain
production storage still withhold restoration. Daily USB SMART is non-waking by
default. Read [USB power and verification](media-backup-power.md) before changes.

## Cached dashboard results

Version 3.3 publishes bounded last sync/scrub results, coverage, pre-sync scan
counts and scheduled array SMART health independently of USB backup enablement.
Upgrade both helpers outside maintenance; no journal reset or extra disk probes
are needed. See [dashboard data and limitations](status-web.md#snapraid-dashboard-v33).

## Dashboard schedule reference

The Scheduled tasks card below Download Removal Rules uses the coordinator's
configured Eastern times and saved scrub mode, including customized backup
weekday, daily USB SMART time and catch-up thresholds. It also lists monthly
verification and app-owned monitor/poll intervals. It is a read-only reference;
it cannot verify host cron enablement or resume a paused schedule. Active job
plans retain their frozen settings through overruns and upgrades.

USB wake/mount remains after successful sync and any scrub, immediately before
backup. Non-backup sessions do not wake USB. After backup, planned monthly
verification, final SMART and reports, confirmed worker exit precedes safe normal
unmount/standby. A USB readiness failure is recorded after array jobs have already
finished; production health and worker termination still govern app restoration.
No routine wake/sleep text is added to Pushover messages. See the
[power workflow](media-backup-power.md) and [status contract](status-web.md#scheduled-tasks-and-usb-power-status).

## Independent USB observation (4.0)

The master OMV installer manages `/etc/cron.d/media-manager-usb-status` for
`media-maintenance backup-observe` every minute. Its independent private lock
lets it run during long coordinator jobs when a visible dashboard tab requests
monitoring; installation/removal includes that
lock in the existing fail-closed setup order. The read-only restricted SSH
`backup_observation` verb uses a delivery nonce rather than a maintenance session
and writes only `media-backup-status.json`. It never constructs a coordinator,
inspects Docker, changes the maintenance marker or authorizes work. Existing
session-matched backup status remains supported.

The observer first sends `backup_interest NONCE` through the existing restricted
SSH agent. The media host reads only the aggregate viewer lease beside the safety
marker. Missing/invalid/expired demand skips USB polling. No additional SSH keys
or permissions are given to the container. One private last-attempt.json prevents
multiple invocations/viewers from creating more than one query per calendar minute.
Closing/hiding the final tab releases demand; abrupt disconnects expire after
45 seconds. In-flight observations may finish. Backup/SMART/sync/scrub schedules
and required safety checks operate normally without viewers.

## Startup grace before resuming processing

The media-host helper retains the active maintenance marker for a full minute
after the last previously running registered media container starts, including Lidarr when enrolled. This also
suppresses Arr diagnostic requests while they initialize. The UI shows the startup
wait through the existing maintenance status. Apps originally stopped remain
stopped; if neither app needs to run, no startup delay is needed.

The helper persists restoration intent, Linux boot identity, Docker container
IDs/start timestamps and a monotonic deadline before waiting. A same-boot retry
waits only the remaining time; a reboot or another app start resets the minute.
Missing/changed identity, paused/restarting containers or state-check failures
keep processing suspended. Interrupted local restoration resumes directly without
stopping the apps again, and never bypasses unfinished jobs.

The restricted finish request acknowledges completion only after this grace and
final identity/state verification. A lost acknowledgement after completion does
not repeat the delay or start/stop apps. Sync/scrub/USB timings continue measuring
only their own jobs; completion notifications follow the final acknowledgement.
No Arr API readiness polling or container/SSH privileges are added to Guard.
Upgrade both host helpers outside active maintenance.


## Optional Lidarr writer enrollment

During an inactive media-host install/upgrade, the master installer discovers an
exact container named `lidarr` and adds it to the existing root-only agent
registration. It preserves the status path, keys, journal and original policies.
Installations without Lidarr retain their existing behavior. Once enrolled, a
missing/replaced Lidarr refuses maintenance or restoration; setup never silently
removes a registered writer. Custom container names require deliberate future
support and are not guessed. Legacy maintenance-only installers do not auto-enroll.

Every new session snapshots Lidarr's Docker identity, original running state and
restart policy alongside Sonarr/Radarr. It remains stopped through sync, scrub,
backup and required observations; only originally running containers restart.
The normal 60-second startup grace includes Lidarr. Existing active sessions keep
their saved writer set; helper upgrades are still forbidden during active work.
Upgrade media first, then OMV, outside maintenance when deploying this change.
Lidarr's optional dashboard API credentials do not authorize Docker operations or
music download processing; maintenance is enforced by its private host registration.

## Failed-hold helper repairs (v4.6)

Normal setup and deployment remain blocked during active maintenance. An explicit
`install.py ROLE --no-update --repair-held-helpers` repairs installed helper code
only during a verified failed hold under runtime locks. It preserves both
journals, saved container states, completed jobs and all holds, without retrying
maintenance or restarting containers. Update the checkout first and follow the
[guarded recovery procedure](guarded-snapraid.md#repair-an-existing-failed-hold-without-restarting-apps).

Registered preflight failures now retain their specific sanitized reason in the
journal, alerts and cached dashboard. The daily coordinator log exists before
preflight/native lock checks; alerts name its actual normal or fallback location.
See [diagnostics and retention](guarded-snapraid.md#v46-locks-diagnostics-and-held-helper-repair).

## Cancelling a session (v4.7)

The confirmed OMV `cancel --confirm-jobs-stopped` command and dashboard Cancel
Maintenance request safely close failed/paused sessions without executing remaining
jobs. Fresh worker, lock, array and SMART checks precede original-state restoration
and startup grace. Cancelled work is not success; history and future obligations
are preserved. See [the cancellation workflow](maintenance-cancellation.md).

## Library management (v5.0)

The OMV installer optionally enrolls a separate five-minute due-work check. The library worker acquires the journal, backup, native guarded and array locks before reading media. It never authorizes maintenance or alters the coordinator journal.
During [read-only inventory](library.md#concurrent-music-manager-reads)
on enrolled systems, the journal, native and array locks are shared with
the Music Manager reader. The standalone USB lock remains exclusive.
Changes require the normal reader drain and exclusive native and array locks.
