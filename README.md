# media-manager

[![Tests](https://github.com/cosmicc/media-manager/actions/workflows/test.yml/badge.svg)](https://github.com/cosmicc/media-manager/actions/workflows/test.yml)

**v5.7.0** · Python 3.12 · Docker Compose · qBittorrent + Sonarr/Radarr

media-manager monitors movie and TV downloads through qBittorrent and the
Sonarr/Radarr APIs. It screens all filenames for `.exe` and selected files for other dangerous extensions,
checks completed videos with ffprobe, and cleans up tracked download files
after Arr confirms that every selected video was imported and the import
grace interval has elapsed (15 minutes by default).

- Optional [Trip Tracker backup coordination](docs/backup-retention.md) keeps
  backups running while preventing automatic pruning during maintenance.
  Requires Trip Tracker 1.6.0 and verified shared locks. Disabled by default.
- Optional [library management](docs/library.md) catalogs movies and TV shows
  in your central PostgreSQL database. Review the inventory first. Once enabled,
  Sunday scans keep managed copies, editions and subtitles, quarantine duplicates
  and extras, and request monitored replacements for confirmed damage.
  The dashboard shows the last scan and outstanding repairs. On OMV, run
  `sudo media-maintenance library-status` to see current progress or why
  the scanner is waiting. Music Manager can read during inventory and
  playback checks. Library changes and repairs still require exclusive access.
  OMV upgrades pause inventory and request an immediate restart after success.
  See the [first upgrade from 5.2 or 5.3](INSTALL.md#upgrade-during-a-library-scan).
- Any `.exe` in a movie or TV torrent disqualifies the release, even if skipped
  or bundled with a playable video. Video size alone never disqualifies a release.
  Guard stops bad releases, requests blocklisting and replacement from the owning
  Arr instance, then asks qBittorrent to delete the tracked data.
- Seeding follows completed-torrent cleanup: confirmed Arr import and ordinary
  import grace, with no extra seeding retention.
- Successful imports are never blocklisted. Pending deletion attempts recheck
  completion, media, and import evidence; uncertainty preserves the download.
- Optional automatic orphan cleanup removes unowned files from the four
  `complete`/`incomplete` `tv`/`movies` folders after 15 observed minutes.
  Empty child directories receive the same wait; the four scope roots remain.
  Includes old leftovers without journal records; no button clicks are needed.
  See [enable orphan cleanup](docs/orphan-cleanup.md#deployment).
- Runs without root privileges, Docker socket access, or a writable media mount.
  A status page runs in the same container behind your authenticated Nginx proxy.
  Its SnapRAID card shows last sync/scrub outcomes, durations, scrub coverage,
  the last pre-sync scan and per-drive scheduled SMART health.
  Error history below the drive tiles shows five incidents per page with error
  counts and timestamps for verified repairs or operator clearance.
  A collapsed Scheduled tasks card shows configured Eastern timings and scrub mode; USB
  power status shows its cached active/standby state and mount status. A USB drive
  tile shows its latest cached SMART health using the array drive colors.
  Drive access combines folders on the same observed filesystem; warning/error
  details expand individually. Recent decisions show five per page for 30 days.
  See [dashboard observations and upgrades](docs/status-web.md#snapraid-dashboard-v33).
- Color-coded live logs and a Docker healthcheck show ongoing polling activity.
- Optional [OMV/SnapRAID maintenance](docs/maintenance.md) stops Sonarr/Radarr and auto-detected Lidarr
  for daily 02:01 Eastern sync and weekly Monday scrub. Above 20% unscrubbed,
  automatic catch-up adds scrubs on other days until the backlog reaches 5% or less.
  These check only data awaiting verification since sync. Monday keeps its regular rotation.
  If files change after sync within the [safety limits](docs/maintenance.md#files-changed-after-sync),
  OMV cancels that scrub, finishes scheduled USB work and restores the apps after health checks.
  The next scheduled sync handles those changes. Other failures still hold maintenance. Media Manager
  waits another 60 seconds before resuming download checks and file processing. No manual
  schedule switching is needed.
  OMV can be a separate NFS server: restricted SSH coordinates the Docker host.
  qBittorrent continues downloading; Docker control stays on that host.
  Optional Pushover alerts cover sync/scrub starts, completion and failures,
  including job times, data accessed and newly verified positions when available.
  Failure alerts show job errors, app state and recovery instructions.
  Independent OMV checks every 60 seconds alert on inaccessible array drives and
  recovery, including while scheduled sync/scrub is paused.
  See [continuous drive monitoring](docs/array-monitoring.md).
  The pre-sync diff reports added and moved files without a count cap, allows up
  to 100 removals, and still checks the removal/update percentage.
  End-of-job SMART reports track disk health and hold apps on critical/incomplete
  readings. SMART alerts list disks with issues or one all-disks-passed summary.
  Recovery Readiness shows cached integrity observations, their age, and gaps in evidence.
  Supported OMV installations can enable guarded repair for up to five bad positions
  on one disk. Pushover reports the repair outcome, and unresolved errors keep
  maintenance paused. See [guarded automatic repair](docs/array-safety.md#enable-guarded-automatic-repair).
  See [array protection and SMART](docs/array-safety.md) and [notification setup](docs/maintenance.md#pushover-notifications).
  The repository includes all three guarded SnapRAID command scripts; the OMV
  installer registers the array and installs their shared engine. See the
  [guarded workflow](docs/guarded-snapraid.md). Trusted OMV configuration symlinks
  are supported without changing their permissions.
  [One installer on each host](INSTALL.md) handles setup, upgrades, the
  `media-maintenance` command, restricted
  key enrollment and OMV scheduling without changing normal SSH access.
- Optional [weekly USB media backup](docs/media-backup.md) runs on OMV each
  Thursday after that session's SnapRAID jobs, keeping Sonarr/Radarr stopped.
  Movie-first capacity management, SMART/thermal protection and read-only dashboard
  reporting reuse the maintenance system. Existing v1.3 backups migrate in place;
  fresh setups remain disabled until registration. The disk can wake/mount for use,
  then unmount/enter standby; daily SMART avoids waking it. Monthly verification
  runs the Monday after the first successful Thursday backup, after SnapRAID,
  checking the saved backup inventory with its own USB power cycle. See [USB power management](docs/media-backup-power.md). This is a single-copy mirror:
  stale backup files are removed before copying replacements.
- The **save** tag exempts a live torrent from every Guard removal rule,
  including completed imports and bad releases. Tag matching ignores case.
- Incomplete downloads with positive total seeders wait for connections.
  Below 80%, removal is allowed after 30 observed days without active seeders;
  a connection resets that clock. With zero total seeders, waits are 3 hours
  below 15%, 3 days from 15–under 50%, and 7 days from 50–under 80%.
  Incomplete downloads at 80% or more and intentionally paused/stopped/queued
  downloads remain protected from timeouts. Rejections request an Arr replacement.
  See the dashboard's **Removal rules** or [timeout details](INSTALL_SUPPLEMENT.md#stalled-download-timeouts).
- Starts with `DRY_RUN=true`: no torrent stop, blocklist or payload deletion.
  Verified retirement and explicit archive-only bookkeeping still work.

## Getting started

Follow the short [master installation guide](INSTALL.md): clone on the media
Docker host and run `sudo ./install.sh`, then do the same on OMV. The launcher
selects the host role by hostname or asks you to choose media or OMV. Use the
same command for future upgrades; see the guide if your checkout predates 3.4.
The scripts preserve settings, keys, journals and existing cleanup overrides.
Run upgrades outside maintenance, USB backups and independent SMART checks; see
[upgrade troubleshooting](INSTALL.md#future-upgrades) for busy lock errors.
The optional [Music Manager read broker](docs/maintenance.md#read-only-music-manager-broker)
requires separate enrollment and target verification. It delays new reads
after guarded maintenance until the resume grace has elapsed.
For OMV backup status errors, see [backup setup and troubleshooting](docs/media-backup.md#upgrade-both-hosts).
For existing installations, see the [v3.0 rename upgrade](docs/rename-upgrade.md):
Docker now uses `media-manager`; saved state and helper filenames remain compatible.
Each question explains which server/app to use, where to find the value and what to enter.
OMV verifies a new coordinator while disabled before replacing direct job schedules.

Keep qBittorrent's “Append .!qB extension to incomplete files” enabled. No
completion hook is required. Guard never targets imported library files;
qBittorrent is the primary deletion mechanism. Guard verifies that the torrent
and all saved download file paths are absent. ffprobe checks video stream
metadata, not full-file integrity or malware safety.

See [setup and upgrades](INSTALL.md), [troubleshooting](INSTALL_SUPPLEMENT.md),
[version history](CHANGELOG.md), and [development guidance](AGENTS.md).
This daemon uses a single changelog; no separate user changelog is maintained.

**v0.6:** independent deletion verification retains unresolved
operations. Optional [completed-download leftover cleanup](docs/deletion-verification.md)
uses a narrowly scoped writable bind and saved file identities. Verified leftovers
are permanently deleted after the final identity check. Fallback quarantine
renames preserve existing payloads even when directory listings are stale.

The installer remembers your cleanup overrides for upgrades. For manual
deployment, see the
[cleanup deployment commands](docs/deletion-verification.md#optional-completed-download-write-access).

**v0.7 filesystem protection:** stale NFS handles and other inconclusive access
failures preserve downloads and retry with backoff. See
[filesystem recovery](docs/filesystem-retries.md).

## Monitor

Open your configured status hostname for an auto-refreshing overview of API
connections, polling health, drive access, recent downloads, pending deletions,
retry holds, 6/12/24-hour event statistics, warnings and errors. No separate web
container is needed. Your Nginx server supplies TLS/authentication; only configured
proxy IPs may reach the backend. See [web status setup](INSTALL_SUPPLEMENT.md#web-status-page).
Recent downloads show up to 100 recorded decisions, ten per page, with First,
Backward, Forward and Last controls. Warnings/errors show only the last 24 hours.
Warnings use the same navigation, group identical repeats, and show filenames,
reasons and next steps in separate colors. Quarantine identity mismatches remain
warnings; unchanged orphan failures notify once across retries and restarts.
Routine cleanup, rejections and dry-run previews are activity messages.
Current orphan safety holds stay visible in retry details until resolved.
Page counts distinguish groups from repeated events; all navigation buttons are
unavailable when the groups fit on one page, without a spinning cursor.
The v1.6 `--status` CLI is replaced by this page; existing history is preserved.

Stale records retire automatically once the torrent and every saved file path
are confirmed absent. For unverifiable legacy records, **Record recovery →
Forget record** archives bookkeeping without deleting files or claiming cleanup
succeeded. Both work in dry run. See [record recovery](INSTALL_SUPPLEMENT.md#record-recovery).

For readable, colored event blocks in a PuTTY/SSH terminal, run from the project
checkout on the Docker host (requires Python 3):

```bash
python3 scripts/watch_logs.py
```

The viewer follows `/config/torrent-guard/torrent-guard.log`, handles rotation,
and fits details to your terminal width. Press Ctrl+C to exit. See
[SSH monitoring options](INSTALL_SUPPLEMENT.md#ssh-event-viewer) for custom paths and use
without host Python.

```bash
docker compose logs -f --tail=100 media-manager
docker compose ps
```

Live logs use green for success, bright cyan for activity, yellow for waiting/warnings,
red for errors/rejections, and purple for dry runs. An INFO `STATUS` line shows
numeric pending-work counts every 60 seconds after completed polls. `HEARTBEAT`
is available at DEBUG. The rotating audit file stays plain text.
Set `LOG_COLOR=never` to disable colors.

Arr import checks run immediately after video validation, then every 60 seconds
by default. `CHECK import` shows active checks; `WAIT import` explains missing
evidence or a confirmed import still within its cleanup grace period.

Download logs identify names and paths. Cleanup failures retry automatically
with increasing delays up to 15 minutes, preserved across restarts. Ownership
Log timestamps and deadlines use Eastern Time with automatic EST/EDT changes
and explicit offsets. Filesystem warnings include Eastern `retry_at`; cleanup and filesystem holds must
both expire before retrying. NFS cleanup supports a guarded private-quarantine
rename when the filesystem rejects the no-replace flag. Ownership
warnings identify the live torrent whose missing metadata blocks removal;
see [cleanup troubleshooting](docs/deletion-verification.md#cleanup-retries-and-missing-metadata).
Zero-data queued or metadata downloads can wait without directories or file
metadata and do not block unrelated cleanup; known overlapping paths stay protected.
With the orphan override disabled, incomplete-directory leftovers remain pending
for manual recovery while eligible completed files can be cleaned. See [recovery steps](INSTALL_SUPPLEMENT.md#leftovers-in-the-incomplete-directory).

The Docker healthcheck reports unhealthy when no poll has finished for 300
seconds, with startup grace and retries. Increase `HEALTHCHECK_MAX_AGE_SECONDS`
for slow or large media batches. Health measures recent polling, including dry
runs and idle polls; it does not certify every Arr API or file deletion.
Docker does not automatically restart unhealthy containers.

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile guard.py deletion.py records.py orphans.py maintenance.py torrent_guard_array.py status_report.py status_web.py scripts/release_notes.py scripts/watch_logs.py
python3 -m py_compile snapraid_guarded.py scripts/guarded_adapter.py scripts/guarded_install.py
python3 -m py_compile scripts/maintenance_install.py scripts/install_maintenance_omv.py scripts/install_maintenance_docker.py
python3 -m py_compile install.py scripts/host_setup.py scripts/app_install.py scripts/enroll_maintenance_key.py scripts/install_prompts.py
python3 scripts/release_notes.py
```

Tests use mocked services and ffprobe. Review a dry run on the actual media
server before enabling deletion. Release preparation validates matching versions
in `VERSION`, `guard.py`, `compose.yaml`, and `CHANGELOG.md`. New versions use
three parts (`5.7.0`, etc.); historical release numbers are preserved. Publishing a version
change on `main` triggers the GitHub release workflow.

For archive requests rejected with an origin error, preserve the browser's Host
at Nginx or configure `STATUS_PUBLIC_ORIGIN` in v2.0 or later. See [archive troubleshooting](INSTALL_SUPPLEMENT.md#archive-origin-and-cleanup-permissions).
Drive capability checks exercise the four cleanup folders using
unique probe files; writable aliases require `compose.orphans.yaml`.

The polling card shows media array free space beside uptime, using the cached
downloads filesystem check. Both this value and Drive access use binary TiB/GiB units. Its once-per-minute updates run only while a
dashboard tab is visible. After a capacity-limited backup, the backup card
shows the estimated extra USB space needed, including reserve and copy workspace.

Compact USB power and mount tiles show non-waking OMV observations. Managed backup
drives are checked every minute and returned to standby when safely idle.
Unexpected awake episodes and available evidence appear in USB wake history.
Power monitoring uses `smartctl -n standby -d TYPE DEVICE` on OMV with the
registered USB device and explicit bridge type (for example, `sat`). It does not
wake the disk. SMART shows the last recorded check. An explicitly labeled example report is
available before backup results exist. Upgrade both hosts with `sudo ./install.sh`
(media first, then OMV) outside active maintenance.

Live monitors retain their last known readings. Old free-space data uses darker
text; old USB power/mount readings show a small exclamation badge. Successful
readings remain cached across restarts until a new measurement arrives. Visible-tab demand
uses normal status refreshes, including behind a Host-rewriting reverse proxy.
Viewer-header or state-storage failures appear as a dashboard warning; hardware
checks stay asynchronous and limited to once per minute.


Lidarr is optional: the installer detects its `lidarr` container for maintenance
and recovers its dashboard URL/API key, prompting privately if needed. Manual
status settings are `LIDARR_URL` and `LIDARR_API_KEY`; no music downloads are
processed. The compact service cards show name/status only, and USB SMART appears
beside the array drive health tiles. See [Lidarr enrollment](docs/maintenance.md#optional-lidarr-writer-enrollment).

For a failed SnapRAID maintenance hold, v4.6 provides private preflight logs and an
explicit helper-only repair that preserves stopped apps and recovery state.
See [failed-hold recovery and log retention](docs/guarded-snapraid.md#v46-locks-diagnostics-and-held-helper-repair)
before upgrading a held system. Maintenance retry remains an explicit operator action.

The corrected v4.6 rerelease also supports existing maintenance markers without
a session field. If helper repair reported a matching-marker error, update the
checkout with `git pull --ff-only` and repeat the documented repair command.

To close a failed or paused session without running its remaining jobs, use
`sudo /usr/local/sbin/media-maintenance cancel --confirm-jobs-stopped` on OMV,
or the dashboard's confirmed Cancel Maintenance request. Worker and array health
checks must pass before original app states and the startup grace are restored.
See [cancellation and recovery](docs/maintenance-cancellation.md).
