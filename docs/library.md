# Library management in v5.0

Run the [two-host installer](../INSTALL.md) on the media host and then OMV.
No SQL, Python package installation, Compose changes or cron editing is required
from the operator. Library enrollment is optional and independent of the USB
backup. It does not migrate the download journal or change Guard's dry run.

## Enrollment on OMV

Choose **y** at the library prompt. The installer installs missing Debian
FFmpeg, CA and psycopg packages. Supply the following when prompted.

- Enter the absolute OMV paths to the existing sibling directories
  `video/movies` and `video/tv_shows`. Registered backup sources are suggested
  when present. Their parent must be on the same enrolled storage for atomic
  quarantine. The installer checks physical mounts, including mergerfs branches.
  Use canonical paths without symlinks or nested mounts.
- Choose an existing non-root playback account that can read the videos with its
  UID and primary group. The default `nobody` works for world-readable videos.
  No permissions change. A denied read leaves the result unknown.
- Enter the base URL and hidden API key for Radarr, then Sonarr, as reachable
  **from OMV**. Prefer HTTPS. Only use HTTP on an isolated trusted network.
  Choose the corresponding root as seen by each application and the numbered
  quality profile for new titles. Existing profiles and monitoring stay unchanged.
- Enter the central PostgreSQL certificate hostname, port (default 5432),
  and trusted CA bundle on OMV. The server must already accept TLS connections
  from OMV for the provisioning and runtime accounts. The installer verifies
  the certificate chain and hostname. It cannot open a remote firewall or
  change the server's authentication rules.
- Provide a one-time PostgreSQL login with CREATEDB, CREATEROLE, connection
  access to `postgres` and ownership or equivalent rights on the target database.
  Enter the password privately. Setup never stores it. It creates
  `media_manager` if missing, initializes an empty dedicated database, creates
  a generated restricted application login and a NOLOGIN reader role, and
  verifies the schema with the application login. The provisioning account
  retains object ownership. Disable its login after setup if desired.
  Existing unrelated databases, conflicting roles and unknown revisions
  are refused. Reruns reuse the saved application login and verify the schema.

OMV stores sensitive settings under `/var/lib/media-manager-library/` with
private permissions. Protect and back up that directory, including the receipt
files, alongside the central database. Never publish the configuration.
The installer schedules `media-maintenance library-tick` every five minutes
to check due work, retries and outstanding repairs. Starting in v5.2 the
cron entry sleeps for 30 seconds before starting the helper, so it normally
runs at 06:00:30, 06:05:30 and so on. The installer updates only the exact
original 5.0 or 5.1 entry in `/etc/cron.d/media-manager-library`. It stops
for review if the schedule was customized. The first eligible tick
starts an **inventory-only scan**. This may span maintenance windows.
It writes private reports and the PostgreSQL catalog. It makes no changes
to library files, registrations or searches.

## Review and activation

On OMV, run these commands in order. Each sudo command can prompt for the
OMV administrator password. Use the checkout for the installer command.

```bash
sudo media-maintenance library-status
sudo media-maintenance library-review | less
sudo ./install.sh --enable-library
```

The status command reads local state without connecting to PostgreSQL or
opening media. `enabled` controls automatic changes. `reviewed` records that
the initial inventory finished. Both can be false while the preview runs.

| Status | Meaning |
| --- | --- |
| `waiting` | Work is due. Check `reason` for the maintenance window, lock contention, health or session checks, or the next scheduled attempt. |
| `running` | A library worker holds the private worker lock. The reason shows its latest stage. |
| `idle` | The preview is ready for review or no work is due. |
| `error` | A check failed. Inspect `last_error` and the last recorded stage. |

The optional `last_progress` shows the last observation and its Unix timestamp.
An older observation alone cannot establish that a worker is running.
After a wait, the reason reflects the latest attempt until a new check starts.
Check again after the next five-minute tick. Keep the coordinator enabled.

Wait for a completed preview before activation. The review lists relative
paths, proposed actions and keeper paths or lookup IDs. Type `ENABLE` at the
installer prompt only after reviewing the report. Normal upgrades never
approve cleanup. The first automatic slot is the next Sunday at 06:00 Eastern.
The worker rebuilds decisions against current files and application data.
The original preview remains available. The dashboard displays the last
completed scan, its age, size and counts. File names stay off the dashboard.

## Weekly operation

- The OMV worker yields from 01:40 to 06:00 Eastern. It also waits for an
  inactive, previously completed OMV session, startup grace, an inactive remote
  agent, no integrity hold and the real journal, standalone USB, native guarded
  and array locks. A first installation must finish maintenance once.
  Held slots resume on an eligible tick. Playback checkpoints survive interruption.
  All parity changes still belong to the maintenance coordinator.
- If the coordinator owns the journal lock, the scanner retries for up to
  15 seconds. It rechecks the maintenance window while waiting and reads the
  journal after acquiring the lock. A busy lock at timeout or an active
  maintenance session leaves the work for a later tick. Overlapping library
  checks leave the active worker's progress alone.
- The scanner reads both roots and both applications. It maps the Radarr file
  and every Sonarr episode file, including one file covering multiple episodes.
  Unmanaged folders need a unique exact lookup. Use `Title (Year)` for movies.
  An ambiguous name, competing folder or unmanaged movie with several main
  videos remains for review. Adding a title uses its existing folder and the
  chosen profile, then requests a targeted rescan. New associations appear
  in the next catalog snapshot after the app recognizes them.
- Keep the playable Arr file for each title or episode. Protect distinct
  cuts (use `{edition-Name}` or a recognized name such as Director's Cut,
  Extended Cut or Theatrical), subtitles including paired IDX/SUB, and
  unknown files. A second resolution of the same edition can be redundant.
  One Radarr instance may track only one copy. An alternate cut is not
  automatically replaced through the primary movie's profile.
- Remove recognized samples, trailers, extras, posters, artwork, NFO, text
  and common metadata files in recognized titles. If the apps regenerate
  artwork or NFOs, review their metadata settings. Protect system directories,
  hidden files and unrecognized types. Remove emptied ancestors of a capture and settled empty season or extras
  folders in managed titles. Keep the managed title roots. Flag misplaced or ambiguous videos.
  A complete redundant season is counted only when all episodes are covered.
- Membership in the download queue, changed files, incomplete multi-episode
  coverage or an unverified keeper prevents destructive matching. Allow files
  an hour to settle. The worker requires live PostgreSQL, storage and application
  validation and rechecks file identity before moving it.
- Probe duration and sample up to five seconds of decoded video near the
  beginning, middle and end. New and changed files are checked first, with
  unchanged videos rotated across 12 weekly buckets to target 90 days.
  Missed slots and unavailable storage can extend the interval. Sampling
  cannot certify the entire video or audio. Repeatable invalid input or
  a settled zero-byte managed file can initiate repair. Timeouts, unsupported
  decoders, I/O failures and inconclusive samples preserve the original.
- Only confirmed damage enters repair. Request a title rescan, confirm absence,
  then target only monitored, affected IDs without a queued download.
  Ordinary missing titles are cataloged only. Missing counts include unmonitored
  and future entries known to the apps. Searches use the existing indexers and
  profiles. Availability is not guaranteed. Recheck imports, verify replacement
  playback, and limit unsuccessful searches to three spaced at least a week
  apart. Failed commands and uncertain submissions need review. Do not replay
  an uncertain request manually without checking the app's queue and history.
- Each automatic pass budgets up to 50 captures and expirations combined,
  reduced by the current SnapRAID removal and percentage headroom. Up to
  50 new registrations are attempted per pass. Deferred files wait for a
  later weekly scan. No SnapRAID limit is relaxed. Other writers can still
  cause a later sync hold. Weekly Pushover counts use the existing OMV keys.

## Installer pause and restart

Normal OMV setup in v5.4 requests a pause through its live setup lock.
The worker checks between inventory operations, finishes the current sample
and saves the partial playback batch. It leaves the weekly slot or initial
preview due. Work already making changes must finish or yield normally.
Setup waits up to five minutes for the worker slot and keeps it through
helper replacement. It still refuses active maintenance and recovery holds.

For the [first upgrade](../INSTALL.md#upgrade-during-a-library-scan), the
installer recognizes the released 5.2 and 5.3 helpers. Only a root-owned
inventory-only worker checking playback with matching code, command,
interpreter, inactive journal and kernel lock ownership can receive SIGTERM
through a process descriptor. It never signals a group or playback child.
An unfinished batch may be checked again. The installer waits for inherited
guards to close. An uncertain identity or busy guard prevents installation.

After success, setup releases its locks and uses a transient systemd service
to request the normal `library-tick` immediately. This rebuilds inventory
and decisions, reuses matching saved playback checks and runs the usual
window, maintenance, storage and approval checks. The per-run count can
restart at zero. Check `sudo media-maintenance library-status` for progress
or a wait. A failed setup does not dispatch a restart. Correct any setup
error and rerun the installer. The five-minute schedule remains in place
if immediate dispatch fails. No manual change to the approval flag is needed.

## Concurrent Music Manager reads

Starting in v5.3, the initial preview and the inventory and playback phase
of an enabled scan can run alongside Music Manager reads on OMV. This
requires the existing [read broker](maintenance.md#read-only-music-manager-broker).
Both scanners can use disk bandwidth at once. Each keeps its own checkpoints.
Hosts without broker enrollment retain the original exclusive workflow.

The library worker holds shared journal, guarded SnapRAID and array locks
through inventory, including playback subprocesses. The standalone USB
and library worker locks stay exclusive. A preview or review-only scan
does not start a new maintenance grace period. Actual maintenance,
recovery holds, backup exclusion and the daily drain window still apply.

Before changes, the worker blocks new broker requests and waits up to
60 seconds for admitted reads to drain. It takes both guards exclusively
and repeats preflight and integrity checks. If the handoff fails, no changes
are made. Check `library-status` for a wait or error. Cleanup, registration,
repair and associated playback rechecks retain exclusive access. The broker
requires its usual grace after release. No manual Music Manager resume
is needed for this automatic pause.

## Quarantine and recovery

The worker moves files into the private sibling
`video/.media-manager-quarantine/<receipt>/payload`. There is no cross-device
copy/delete fallback. Disk space is still used until expiry. On a later
automatic scan, files at least seven days old become eligible for permanent
removal after their private identity is verified. Damaged files also need
a verified replacement. Duplicate keepers and repaired replacements are
rechecked before expiry. Hard links can reduce actual recovered space.
The USB mirror does not back up quarantine. It can propagate library removals.

For recovery, suspend the library cron entry outside active work and verify
the worker has stopped. Inspect the matching root-only
`/var/lib/media-manager-library/receipts/<receipt>.json` and the captured
object. Preserve both if a move or purge was interrupted. Restore only after
checking the original path, its parent and any replacement. Never overwrite
a live file or edit an identity to make an expiry pass. Keep protection
enabled for the maintenance journal and array throughout recovery.
The maintenance uninstaller removes the exact library schedule, helper code
and cached dashboard report. It preserves the database, private settings,
receipts and quarantined files. Check enrollment before reinstalling.

## Using the catalog from another app

Grant the existing `media_manager_reader` group role to a separate read-only
application login through your PostgreSQL administrator. The role can connect
and query the following views in the `library` schema. It cannot edit inventory
or access private repair details.

```sql
SELECT title, year, edition, path, playback FROM library.library_movies;
SELECT title, tvdb_id, monitored FROM library.library_tv_shows;
SELECT series_title, season, episode, title, path FROM library.library_episodes;
SELECT * FROM library.library_missing_media;
SELECT * FROM library.library_statistics;
SELECT * FROM library.library_recently_added LIMIT 50;
```

Paths are relative to the corresponding library root. Dates for playback checks
are Unix seconds. Inventory replacement is transactional. The previous complete
catalog remains visible if publication fails. Cleanup and repair events are
recorded separately from weekly snapshots. A database row alone never
authorizes a file operation.
