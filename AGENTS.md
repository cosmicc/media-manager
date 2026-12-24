# AGENTS.md — media-manager

This is the root-level coding-agent guide for Codex and maintainers. Read alongside the current code, README.md, compose.yaml and test suite before changing behavior. The code at HEAD is authoritative if anything here is outdated.

## Name and release compatibility

The product, GitHub repository, Docker project/service/container/image, logger and
HTTP identity are `media-manager`. Preserve existing storage/configuration/sidecar
filenames, Python module imports and quarantine names; these are compatibility
contracts, not branding. The old container name and generated markers may appear
only in migration/compatibility code and tests. Read [rename upgrades](docs/rename-upgrade.md)
before changing installer detection or deployment. Build before stopping the old
container, disable its restart policy, verify exit before starting the replacement,
and remove only stopped container metadata after the replacement is healthy.
Never remove state/volumes. Refuse ambiguous dual deployments. Preserve old log
rendering and accept only exact owned legacy cron/adapter blocks for rebranding.
Use the [release workflow](docs/releasing.md) for explicitly authorized releases.

## Trip Tracker backup retention

Read [the lock protocol](docs/backup-retention.md) before changing the tick,
guarded workflow or enrollment. Keep idle publication under the canonical
journal and shared native and array locks. Deny before preparation and
resumption. Preserve the pinned guard, flock and POSIX exclusion and durable
denial. Run `python3 -m unittest discover -s tests -p test_backup_retention.py`
and the full suite. Local tests cannot certify cross-host lock propagation.

## Purpose and deployment

media-manager is a long-running Python 3.12 daemon deployed via Docker Compose on a media-management host running qBittorrent, Sonarr and Radarr. Sonarr/Radarr select torrent releases; qBittorrent downloads them. The guard discovers fake releases with dangerous file extensions, confirms finished torrents contain actual video, asks the responsible Arr instance to blocklist bad releases, and removes bad downloads with qBittorrent's deleteFiles=true. Valid completed torrents should be removed with data only after Sonarr/Radarr has demonstrably imported every video file and the import grace interval has elapsed.

The highest priority is preventing deletion of useful, unimported media. API outages, ambiguous ownership, missing/moving files and incomplete import history must not be treated as proof of a bad torrent or a completed import. Missing metadata alone is inconclusive; v1.5 applies explicit observed timeouts only to torrents tagged movies or tv, as described below.

v1.9 adds an independent operator-authorized orphan policy: read
[orphan cleanup](docs/orphan-cleanup.md) before changing discovery, timers,
ownership checks or its four writable download scopes. It removes unowned files
without import evidence after 15 continuously observed minutes; this supersedes
older prohibitions on discovering unknown leftovers and incomplete-root cleanup
only within the four dedicated tv/movies folders when explicitly enabled.

A bounded HTTP status server runs inside the Guard container behind an authenticated Nginx proxy; its backend is restricted by connecting IP/CIDR. HTTP reads use cached diagnostics and current bookkeeping; background capability probes may create/remove their own test file only in state and scoped cleanup aliases. The explicit archive-only bookkeeping endpoint is described below. There is no qBittorrent completion hook, Docker socket access or external database server in Guard. Standard Compose uses a read-only download mount. An explicit cleanup override can additionally mount only the completed-download directory writable. Guard must never have writable library mounts or target library files. The app polls qBittorrent and Arr APIs and records cleanup operations in a local SQLite journal.

## OMV library management (v5.0)

Read [library operations](docs/library.md) and the maintenance, backup and
array guides before editing this workflow. Only the separately enrolled OMV
worker may capture library files. Keep Guard and the USB mirror read-only
toward production libraries. Preserve first-run inventory and explicit approval,
weekly Eastern scheduling, maintenance priority, private receipts, playback
checkpoints and seven-day minimum retention. Never infer a deletion from a
database row or a missing Arr record. Only confirmed damage permits a targeted
monitored search. Keep approval, root binding and database provisioning inside
the master installers. Run all test_library suites including the isolated TLS
cluster as an unprivileged user with initdb, pg_ctl, openssl and psycopg.
Keep the six library sidecars together, use the approved dashboard palette,
and verify the installed entry outside the checkout. Never run integration
tests against a production catalog, API or media root.

For v5.2 library scheduling, preserve the 30-second cron offset, bounded
15-second journal wait, Eastern drain checks and post-lock admission gates.
The separate library directory flock serializes status updates across ticks.
It never authorizes media access. Keep `library-status` local and distinguish
live work from saved progress. Migrate only the exact prior library cron
entry and keep both versions recognizable on uninstall. Run the real-flock
and installed entry tests in `tests/test_library_setup.py`.

For v5.3 shared library scans, keep the journal, native and array guards
shared only for inventory on hosts with the reader protocol. Keep the
standalone backup and library worker locks exclusive. Never pass a shared
scan to SnapRAID or start changes before the priority drain and both
exclusive guards. Test child inheritance, handoff failure, review-only
passes, repairs and resume grace with the library and broker suites.
See [library coordination](docs/library.md#concurrent-music-manager-reads).

For v5.4 normal OMV setup, read [installer pause and restart](docs/library.md#installer-pause-and-restart).
Keep the worker slot between setup and journal locks. Use cooperative scan
checkpoints, a bounded drain and a fresh installed tick after successful
setup and lock release. Only the pinned 5.2/5.3 read-only playback preview
can receive a pidfd signal. Never signal an enabled or unidentified worker.
Preserve controls, receipts, schedules, active holds, playback cache and
rechecks across installer re-exec. Test `scripts/library_upgrade.py` with
the library, setup-lock and uninstall suites. Keep ordinary uninstallation,
approval and held-helper repair outside the automatic resume path.

## Integrated USB media backup (v3.0)

Read [media backup workflow](docs/media-backup.md) before changing its engine,
health, supervision, migration, protocol, scheduling or status. `media_backup.py`
retains the root-v1 movie-first mirror; `media_backup_health.py` owns USB SMART and
thermal gates; `media_backup_common.py` owns shared primitives/private audit;
`media_backup_control.py` validates config, coordinates workers and sanitizes status;
`media_backup_migration.py` owns archived migration/cleanup/rollback.
`media_backup_power.py` owns the OMV-only wake/mount/standby lifecycle; read
[power workflow](docs/media-backup-power.md) before changing it. These are one
root-owned helper bundle on both hosts; only OMV executes backup/SMART operations.
The extensionless installed `media-maintenance` entry point registers
its running module as `maintenance` before importing sidecars. Preserve this
canonical alias for lazy backup imports; do not install a second coordinator copy.
Test actual backup commands outside the checkout with an isolated Python import
path, not only `--help` (`tests/test_installed_maintenance.py`).

New sessions snapshot the flat `media_backup` section in the existing OMV JSON.
Thursday backup follows every planned SnapRAID job and its required observations,
independently of Monday or catch-up scrub. Never append to old active plans or use
current date to reinterpret an overrun. Manual/retry sessions do not consume the
weekly slot; missed sessions are reported without late automatic execution.
Defaults: disabled until registration, required SMART, 45/55/below-45/60 C thermal
warning/pause/resume/abort, 3600-second continuous pause and 900-second transfer
stall limit. Exclude intentional pauses/throttling from stall detection.

A forked worker inherits the maintenance and legacy standalone locks; persist its
boot/PID/start identity before releasing writes. Parent death cancels at checkpoints.
Never restore while a worker could still write, including kernel-blocked I/O. A
terminated USB-only failure can restore only after fresh production health and
source checks; keep the USB outcome failed. Generic retry cannot reopen a running
USB phase. Preserve accepted SMART baselines on counter increases; only explicit
healthy acknowledgement archives/replaces them. Daily USB health is independent
at 07:00 Eastern and cannot block production SnapRAID or overlap the active monitor.

Migration is explicit, locked, archived and preview-first; disable legacy timers
before integrated enablement, preserve every registration and existing media.
Cleanup requires an integrated successful run; rollback leaves schedules disabled.
No production deployment, destructive backup or migration happens automatically.
Dashboard palette remains [navy/cyan](docs/status-palette.svg); bounded status is
read-only and uses fixed fields, numeric observations and filename basenames.
Run `tests/test_media_backup*.py` plus all root checks. Syntax-check all backup
modules. Do not claim fixture tests validate the real SAT bridge, XFS, NFS or disks.

## Music Manager read admission

The opt-in broker uses the existing guarded SnapRAID and array/USB lock
inodes. Read [the broker contract](docs/maintenance.md#read-only-music-manager-broker)
before changing either writer entry point or the installed helper bundle.
Never start the broker as part of a normal install and never grant mutation
leases. Preserve maintenance priority, the durable coordinator journal hold,
and guard lifetime through the last admitted subprocess descriptor.
Start standalone resume grace only after both guards can be acquired,
and preserve the boot-bound observation across broker restarts.
OMV setup and recovery may exempt only the documented installed broker command
from the worker scan. Retain the existing journal, backup and array lock checks
and keep the uninstaller's live-broker refusal. Install the admission sidecar
before replacing the helper. Leave service restart to the operator after upgrade.
Run broker, setup-lock, cancellation and installed-helper tests plus root checks.

## Schedule and USB status dashboard (v3.6)

The Scheduled tasks card below Download Removal Rules reads bounded `schedule`
fields inside the existing cached `snapraid` payload. Generate timing values from
runtime constants and validated settings; active sessions retain frozen backup
settings. Do not probe cron or disks from publication/rendering or infer enabled
host jobs from configured schedules. Keep unknown/stale/disabled states explicit.
Read [scheduled task status](docs/status-web.md#scheduled-tasks-and-usb-power-status)
and run `tests/test_scheduled_tasks.py`, backup power tests and the root checks.
USB stays asleep through sync/scrub, wakes/mounts immediately before backup, and
finishes backup/monthly verification/reports before reaping and safe power cleanup.
A USB-only failure does not bypass production health or worker-exit checks, and
cannot alone block otherwise safe restoration. Standby gets at most three same-method requests, each followed by a ten-second
settle and non-waking query. Retry only on confirmed active/idle; refresh device,
production protection and unmounted checks before each request. Unknown/missing/
unsupported observations stop retries. Routine completion Pushover copy
omits power commentary; cached web status retains timestamps and actual outcomes.

## SnapRAID dashboard (v3.3)

Read [dashboard observations](docs/status-web.md#snapraid-dashboard-v33) before
changing array result projection or publication. OMV retains `snapraid_status`
independently of a new session's job plan. Only bounded fixed fields and logical
drive names cross `array_status:` through the session-matched restricted agent;
no paths, serials, raw output, new probes or job-control permissions. Publication
is best effort, independent of USB enablement, and cannot change safety decisions.
Use the approved [navy/cyan palette](docs/status-palette.svg), with semantic
SMART tints and neutral Unknown for incomplete readings. The two recovery/detail
cards are removed from the browser; backend archival compatibility remains.
The Recovery Readiness card reads only cached evidence and uses observation
timestamps. Distinguish configured parity from demonstrated recovery capability,
retain past successful job dates separately, and leave missing evidence Unknown.
Read the dashboard guide and test stale critical, partial and older agent data.
If the verified writer set is Sonarr, Radarr and Lidarr, keep repair attestation
session-matched and require the enrolled identities, stopped state, disabled
restart policy, and client flush. Attestation alone never grants write access.
Do not infer a repair log dialect from `vnone`; match the validated executable
digest and retain tests for the corresponding structured output.
Before changing an integrity write gate or incident recovery, read the
[automatic repair guide](docs/array-safety.md#enable-guarded-automatic-repair).
Preserve the private incident ledger, recovery copies and sync intent. Require
the live journal, USB and guarded array locks through repair verification.
Preserve an uncertain reservation across retries and cancellation. Do not infer
repair success from process exit, a zero bad-position count, or stale health.
Enforce a hard maximum of five distinct bad positions on one registered disk
for new automatic fixes. Keep the old ledger scope bounds for existing records.
Pushover must include detected counts and distinguish a skipped fix, a failed or
interrupted attempt, failed verification, and a verified automatic repair.
Leave skipped, failed or unverified repairs held for manual intervention.
Run `tests/test_bundled_snapraid.py` and `tests/test_pushover.py` plus root checks.
Display recent integrity incidents below the SnapRAID drive tiles in five-row
pages with the existing palette. Publish up to 20 newest sanitized observations
through the existing 8-KiB status contract. Drop only older public history rows
to fit. Backfill from the atomic private ledger and retain numeric unmarked scrub
errors in the coordinator journal. Keep timestamps for verified repairs and
operator clearance distinct. Test protocol bounds and desktop/mobile pagination.

## Project structure

- maintenance.py, tests/test_maintenance.py, tests/test_maintenance_remote.py —
  OMV scheduler, restricted SSH agent on the separate Docker host, and read-only
  container status. Read [maintenance workflow](docs/maintenance.md)
  before changing schedules, Docker control, failure/restart handling or markers.
  Never grant Guard Docker socket access or SSH credentials. Root controls run
  independently of Guard dry run. OMV must receive session-matched SSH stop/NFS
  flush acknowledgements before jobs; only its agent writes Guard's local marker.
  Daily sync starts at 02:01 Eastern after the 02:00 hold. Monday remains the
  weekly scrub baseline. New OMV sessions additionally scrub daily above 20%
  unscrubbed until coverage reaches 5% or less; read the automatic catch-up
  section in the maintenance guide. There is no manual schedule mode. Require
  fresh complete healthy status after sync to add an extra scrub, freeze that
  decision before execution, and persist post-scrub observation intent with
  job success. Unknown coverage retains mode and the weekly plan, never grants
  an extra scrub or certifies completion. Preserve registered guarded values/checks. Read docs/guarded-snapraid.md for the
  bundled engine, exact legacy migration and continuously locked gate reuse.
  Preserve recorded plans, thresholds and pending observations across restarts,
  day overruns and upgrades; old active sessions keep their original plans.
  Never restore between planned jobs or on failure. After restoring original
  Sonarr/Radarr states, retain the active Guard marker for a full 60-second
  startup grace before acknowledging finish. Persist a boot-bound monotonic
  deadline and Docker start identities; retry remaining time on the same boot,
  reset after a new start/reboot, and keep the hold on uncertainty. A saved
  restoration intent resumes directly without re-stopping apps or rerunning jobs;
  it cannot bypass unfinished jobs. See the startup-grace section of the guide.
  Update host-installed helpers on both hosts outside active maintenance; the
  every-minute OMV cron job does not need a separate weekly schedule.
  Pushover is optional and sent only by OMV; read the notification section in
  the maintenance guide before changing hooks, credentials or event deduplication.
  Persist attempts before bounded HTTPS delivery; never let notification/status
  failures change job authorization, holds or restoration. Alert success only
  after session-matched finish acknowledgement. Keep keys out of journals/logs.
  SMART notifications list only disks with warnings/critical issues and retain
  incomplete-check diagnostics. Use one all-disks-passed summary only for complete
  healthy readings; preserve full private observations and existing health holds.
  Pushover bodies omit redundant timestamp headers and scrub-age charts; status
  prose begins at "The oldest block was scrubbed" when available. Measure script
  execution with monotonic time, excluding alerts/status/preflight/restoration.
  Save successful whole-second durations in additive job_elapsed_seconds journal
  fields with job success; retries clear only their own duration. Never invent
  timing for legacy/interrupted jobs. Completion alerts use at most two adjacent
  units (days/hours, hours/minutes, minutes/seconds), omitting smaller units.
  Preserve structured job failures and attempt counts across polls/restarts.
  Failure alerts use fixed reason labels/exit codes, not raw exception/script
  output. Read-only session-matched agent status may include identity-checked
  app states; old/unreachable agents mean unknown. No status call controls jobs.
  Deduplicate failed-job alerts per attempt; keep recovery guidance ahead of
  bounded status summaries. Catch-up thresholds are configurable start/stop
  integers (default 20/5); preserve hysteresis in OMV's existing journal. Warn
  once per unavailable-coverage incident and after three measured successful
  scrubs without measurable progress. Prefer validated position counts to
  whole percentages for this warning only. Keep threshold decisions on healthy
  status percentages. Freeze the catch-up plan in new OMV sessions. Only
  extra bundled scrubs use `-p new` without `-o`. Preserve registered Monday
  and standalone plans, legacy sessions and targeted `-p bad` verification.
  Measure accessed MB and newly verified positions separately from the same
  guarded attempt. Keep optional telemetry out of authorization and the
  restricted agent protocol. Test Monday overlap, retries and rounded progress
  in the bundled, catch-up and Pushover suites.
  Do not treat a warning as permission to alter script limits or job holds.
  Scheduling works with Pushover disabled; reuse collected status in alerts,
  discarding earlier snapshots on failure so alerts collect fresh evidence.
  Status collection defaults to 120 seconds; optional
  OMV snapraid_status_timeout_seconds is an integer from 10 to 600. Preserve a
  bounded partial report on timeout and distinguish launch/output errors without
  sending private exception text. Never bypass an active hold to install an upgrade.
- The independent `watch-array` command, `tests/test_array_watch.py`, and OMV
  `/etc/cron.d/torrent-guard-array-watch` check accessibility every 60 seconds.
  Read [continuous array monitoring](docs/array-monitoring.md) before changing
  inventory, probes, incident delivery, installer or uninstall behavior. Keep
  its private journal/lock separate from maintenance so paused schedules and
  running sync/scrub do not suppress observations. No watcher result controls
  jobs, apps or maintenance holds. Preserve enrollment preflight, expected
  mount UUID/target, kernel backing-device state and directory/device checks.
  Fork probes have a 20-second deadline; a stuck child retains the inherited
  flock to prevent worker accumulation. Never wait indefinitely for killed I/O.
  Persist alert attempts before delivery; incomplete probes never claim recovery.
  Master setup owns only its dedicated cron file, not OMV-generated cron files;
  acquire the watch lock before bundle upgrades/removal. Legacy installers do
  not add this schedule. No Guard privileges or extra credentials are needed.
- torrent_guard_array.py, scripts/guarded_adapter.py, tests/test_array_checks.py,
  tests/test_guarded_adapter.py, tests/test_maintenance_array.py — read
  [array safety and SMART](docs/array-safety.md) before changing pre-sync gates,
  metric classification/history, health holds, shared-script adapters or recovery.
  Report added and moved counts without a cap. Enforce a 100-file removal limit,
  the four other registered limits and the removed/updated percentage guard at both
  bundled sync gates. Blocked gates
  replace sync-start alerts with safe counts/reasons.
  Critical/incomplete required SMART checks latch review holds; only explicit
  retry rechecks health, without repeating completed jobs. Discover physical
  data/parity devices from the guarded array and verify identities. Never start
  tests, guess missing counters, overwrite unknown history or weaken UUID checks.
  Host helper code is a bundle with torrent_guard_array.py; install its sidecar
  before the entry point. Preserve private SMART history/shared-script backups
  during uninstall. High priority applies to safety/critical diagnostics, never
  makes notification delivery into job authorization. No Guard device access.
- install.sh, install.py, scripts/host_setup.py, scripts/app_install.py,
  scripts/enroll_maintenance_key.py, tests/test_host_setup.py — recommended
  media-first then OMV installation/upgrade. The executable POSIX-shell launcher
  requires root, matches only the six documented hostname aliases ignoring case,
  and uses the shared numbered host-role prompt for unknown/failed lookups.
  Keep the menu in scripts/install_prompts.py via ask_with_help(); never evaluate
  hostname/input text, add a default role, automatically sudo, or bypass Python
  installer gates. Resolve companions relative to the script, quote arguments,
  preserve installer flags/exit status, and run tests/test_install_shell.py plus
  sh -n install.sh after changes. Explicit Python role commands remain supported.
  Read INSTALL.md and
  [installer workflow](docs/maintenance.md#installer-behavior-and-prerequisites).
  Fast-forward as checkout owner without discarding edits; retain `.env`,
  existing bind-mounted `/state`, runtime IDs, status port and standard Compose
  overrides. Upgrade recognized root-owned helper bundle code, never reset journals.
  Only the dedicated service home's documented legacy ownership/bare-key/lock
  migrations may be repaired. Do not change normal SSH settings or restart SSH.
  OMV may use interactive administrator SSH/sudo once to enroll its dedicated
  public key; never capture/store passwords. Require trusted host pins and
  session-matched inactive check before enabling OMV's native coordinator job.
  Preserve original direct job definitions in root-only setup.json and update
  only the two exact guarded-script jobs plus the unique coordinator. Hold local
  setup/runtime locks and refuse active maintenance. Guard gets no SSH/Docker access.
  OMV setup passes `backup_lock` to `Uninstaller.locks(backup_lock_factory=...)`:
  acquire journal, watcher, standalone backup (create if absent), then array locks.
  Never nest a second backup acquisition or unlink/replace lock files. Hold locks
  through setup/upgrade and unwind on failure; handle `BackupError` at entry.
  Default uninstaller/media-host behavior still locks existing files only. Checkout
  update releases locks before re-execution; the new process reacquires and rechecks.
  Run `tests/test_host_setup_locks.py` for real-flock/order/cleanup regressions.
  New OMV cron objects must use the new-object identifier returned by native
  defaults, never an invented UUID. Create disabled, read back OMV's assigned
  UUID and persist it before disabling direct jobs or enabling the coordinator.
  Tests must model OMV's missing-record update refusal and interrupted creation.
- scripts/install_prompts.py, tests/test_install_prompts.py — shared guidance
  for every installer/uninstaller question. Identify which host/app provides the
  value, the command or settings page to find it, accepted copy format and any
  default/choice consequences before reading input. Register all new questions
  here and use ask_with_help()/Installer.question(); keep secret readers hidden.
  Fingerprints must come from the media host's console or an already trusted
  administrator session. Never show a scanned fingerprint as an answer to copy.
- scripts/install_maintenance_omv.py, scripts/install_maintenance_docker.py and
  scripts/maintenance_install.py — legacy maintenance-only, non-overwriting
  installers. Keep their verify-only reruns compatible: unchanged bytes/modes/
  mtimes, no scheduling or deployment. The new master installer adds upgrade
  behavior explicitly; do not silently change these legacy entry points.
- scripts/uninstall_maintenance_omv.py, scripts/uninstall_maintenance_docker.py
  and scripts/maintenance_uninstall.py — explicit maintenance-only reset of
  current or manually installed v2.1 setup. Read the uninstall section of the
  maintenance guide. Refuse active/unreadable holds, running jobs, busy locks,
  enabled coordinator cron entries and unexpected directory contents. Never
  remove Guard's main SQLite/logs, original SnapRAID scripts or normal SSH keys.

- guard.py — API, polling and journal orchestration:
  - Config, ArrInstance, required, boolean, api_url: environment/config parsing and validation.
  - Http: urllib requests, form/JSON handling, cookie jar, HTTP errors.
  - Qbit: login, torrent/file listing, stop/pause and deletion with data.
  - ArrApi: matching queue items by infohash, blocklist queue entry, paginated import history.
  - selected_files, normalized_name, effective_extension, video_files, classify: metadata filtering.
  - torrent_app, is_complete: categories/tags, scope and completion.
  - MediaValidator: safe download path mapping and ffprobe verification.
  - import_confirmed: strict import-history evidence before successful-download cleanup.
  - PendingStore: persistent SQLite pending operations and phase updates.
  - Guard.poll, Guard._reject, Guard._process_pending: orchestration and retries.
  - setup_logging, main: rotating logs, continuous polling and error recovery.
  - ConsoleFormatter: safe bright ANSI console palette; plain rotating audit files.
  - write_heartbeat, healthcheck: atomic completed-poll marker and read-only Docker check.
- tests/test_guard.py — metadata classification, API, queue, journal and deletion failures.
- tests/test_v02.py — completed-media validation and import-history cleanup.
- tests/test_v03.py — incomplete/complete directories, .!qB, path containment and moves.
- tests/test_v031.py — qBittorrent 5.2+ login compatibility.
- deletion.py — saved file manifests, independent absence checks, and guarded completed-download quarantine/unlink operations.
- tests/test_deletion.py — actual temporary-file and SQLite tests for verification, leftover removal, library protection and restart/race handling.
- orphans.py, tests/test_orphans.py, compose.orphans.yaml — independent 15-minute
  absence cleanup; read [orphan workflow](docs/orphan-cleanup.md).
- records.py, tests/test_records.py — absence-based retirement, preserved audit archives, durable archive-only requests; read [record retirement](docs/record-retirement.md) before changing these paths.
- tests/test_nfs.py — stale-handle deferral, bounded backoff, persistent access holds and completion-independent retention.
- Dockerfile — Alpine Python 3.12, ffmpeg/ffprobe, non-root UID/GID 1000:1000.
- compose.yaml — container with read-only root, no Linux capabilities, no new privileges, temporary /tmp, persistent /state and read-only /downloads.
- compose.cleanup.yaml — explicit opt-in writable completed-download bind; never mount the download parent or library writable.
- .env.example — nonsecret examples; real .env MUST stay untracked.
- .gitignore and .dockerignore — ignore credentials, DBs, logs, caches and build artifacts.
- README.md — concise user-facing overview and getting started.
- INSTALL.md — short master guide: clone and run one script on each host, also for upgrades.
- INSTALL_SUPPLEMENT.md — preserved detailed manual setup, configuration and troubleshooting; keep section links here.
- CHANGELOG.md, VERSION — version history/version; update together for application releases. Do not maintain RELEASE_NOTES.md or a separate user changelog.
- scripts/release_notes.py — validate version consistency and extract the current changelog entry for release automation.
- tests/test_cleanup_safety.py, tests/test_release.py — cleanup retry authorization and release metadata regression tests.
- scripts/watch_logs.py — read-only SSH event blocks, width-aware wrapping, bright dark-shell palette, file rotation and partial-write handling; shipped as /app/watch_logs.py.
- tests/test_watch_logs.py — viewer rendering, control escaping and actual-file follow/rotation checks.
- tests/test_stalled_timeout.py — independent inactive/zero-total-seeder timers, tag scope, recovery races and real-file verification.
- tests/test_metadata_timeout.py — persisted observation deadlines, Arr-first zero-payload rejection, dry-run/restart safety and metadata-recovery races.
- tests/test_monitoring.py — palette isolation, terminal-control escaping and completed-poll health checks.
- status_report.py, status_web.py, web/, tests/test_status.py — cached diagnostics, persistent monitoring history and the single-page HTTP status server; read [status workflow](docs/status-web.md) before modifying these paths.
- docs/status-palette.svg, docs/status-concept.png — approved dark navy/slate and cyan palette and layout reference; example values are design fixtures, never production defaults.
- docs/log-palette.svg — approved bright log palette with light/dark reference samples. Green success, bright cyan activity, yellow waiting/warnings, red errors/rejections, purple dry run; exact ANSI shades follow the terminal theme.
- docs/deletion-verification.md — required reading before modifying file verification, cleanup permissions, journal manifests, quarantine recovery or deletion safety. Contains v0.6 deployment and validation details. Verified leftovers are permanently unlinked; quarantine is only a temporary identity-check step unless safety checks fail.
- docs/filesystem-retries.md — required reading for v0.7 unresolved filesystem errors, NFS ESTALE handling, ffprobe I/O interpretation, retry persistence and recovery.
- .github/workflows/test.yml — Python unit tests and syntax checks on push/PR.
- .github/workflows/release.yml — validates tests and publishes a stable vVERSION GitHub Release explicitly marked Latest when VERSION changes on main or via dispatch.
- LICENSE — preserve license and honor it for dependencies.

## Runtime flow

1. Poll qBittorrent GET /api/v2/torrents/info?filter=all every POLL_SECONDS (default 5 seconds).
2. Route a torrent to Sonarr or Radarr using the exact configured qBittorrent category and/or tv/movies tag. Conflicting ownership is skipped.
3. Use GET /api/v2/torrents/files?hash=HASH to screen all owned, unprotected releases for .exe on each poll, including skipped files (priority zero), before age, acceptance cache, timeout and media checks. Preserve save and filesystem holds and imported journal isolation. Wait when metadata is unavailable. Only selected files count for other dangerous extensions, video checks and REJECT_NO_VIDEO. MAX_AGE_HOURS (default 24) limits ordinary early selected-file screening. A small video alone never authorizes rejection. See [removal rules](docs/removal-rules.md).
4. For bad releases, create a durable rejection in PendingStore. Processing must first stop qBittorrent, obtain a matching Arr queue item by infohash, call Arr rejection/blocklisting while keeping the torrent in qBittorrent, then explicitly ask qBittorrent POST /api/v2/torrents/delete with hashes=HASH and deleteFiles=true. Verify the torrent record disappears. Keep the download if its Arr blocklist outcome cannot be confirmed; never let Arr remove the torrent first.
5. Seeding states (`uploading`, `stalledUP`, `forcedUP`) follow completed-torrent
   cleanup with no extra seed-time or ratio retention. Require confirmed Arr
   import and the ordinary grace before removal with data. For completed torrents, respect progress, amount_left, completion_on, moving/checking states and the completed settle delay. Only inspect files after they are in the configured final completed directory. Confirm all selected video files using ffprobe readable video stream metadata. If paths are moving, absent, unreadable, or unsafe, DEFER rather than reject. A completed release with no video or an actual invalid ffprobe result can be rejected.
6. Valid video remains in qBittorrent awaiting matching Arr history. GET /api/v3/history paginated with page/pageSize/sortKey=date/sortDirection=descending. Match downloadFolderImported (string or numeric 3, never numeric 5) and downloadId to the same torrent infohash, require import occurred after added_on, and require the import age >= IMPORT_GRACE_MINUTES (default 15, minimum 10; existing environment values override the default). Check history immediately after media validation and repeat at IMPORT_CHECK_SECONDS; the cleanup grace does not delay history checking. Report missing/partial/mismatched evidence and confirmed-import grace separately at INFO when the reason changes. Displayed grace deadlines use Eastern Time (America/New_York), with EST/EDT and numeric UTC offset. Multiple selected video files require import evidence for all of them. An absent queue item or a completed qBittorrent download alone is NEVER proof of successful Arr import.
7. Once all import and retention criteria hold, delete the qBittorrent torrent plus its tracked data without blocklisting the successfully imported release. The Arr-managed main movie/TV library must remain intact; imported hardlinked or copied files should not be removed.
8. Log ACCEPT metadata/completed, REJECT candidate, DEFER validation, WAIT import, DRY RUN, PENDING, CLEANUP, DELETE, CLEANED, warnings and errors. Pending journal phases must be restart-safe and idempotent.

### Metadata timeout (v1.5; introduced in v1.0)

Track owned `metaDL`/`forcedMetaDL` torrents independently of `MAX_AGE_HOURS` in
`metadata_wait(hash, added_on, app, first_seen)`. Require an explicit `movies` or `tv` tag and fail only after more than 600
seconds since first observation, preserving time across restarts/API outages;
reset on observed state exit/absence, ownership/incarnation change or clock
rollback. Switching between metadata states keeps the same timer. Dry-run
updates only the in-memory copy and must not mutate timer rows during polling.

Pending `kind=metadata` uses rejection phases (match/arr/delete/verify), never
import cleanup. Empty-file removal requires explicit zero-payload counters and
no filesystem hold. Save validated v2 `metadata_only` evidence before stopping;
recheck empty files, zero counters, state and incarnation on pending retries and
before deletion. Stopped states allow recovery after Guard stops a failed magnet.
Arr must confirm blocklisting before qBittorrent deletion. Recovered metadata,
prior payload, missing counters/API failures retain the torrent for review.
A v2 zero-payload audit has no filesystem targets and is never accepted by the
ordinary file verifier or local unlink path. Its CLEANED label reports client
absence only, explicitly without claiming filesystem absence. Preserve existing
v1 file evidence, journals and audits. See INSTALL_SUPPLEMENT.md and the deletion guide.

### Removal protection and incomplete-download timeouts (v1.9)

Read [removal rules](docs/removal-rules.md) before changing save-tag checks,
metadata/stall timers, pending authorization or the dashboard policy reference.
An exact case-insensitive `save` tag is an absolute live-torrent exemption,
including completed/imported and bad-release cleanup. Check it at every action
boundary. It ends on tag removal or manual client removal; no permanent file
ignore rule is stored. Existing ownership checks protect live saved payloads.

Positive total seeders protect shorter incomplete-download timeouts. Below 80%,
thirty **observed** days with zero active connected seeders can override that
protection; an active seeder resets the clock. Torrent age is not authorization.
Keep zero-total-seeder percentage bands (3 hours / 3 days / 7 days), 80% incomplete
retention, intentional pause/queue exclusions, replacement-before-deletion and
fail-closed filesystem checks. Policy 4 invalidates old age/seeder authorizations
without erasing state. Only save exempts bad releases and completed imports.
The web rules panel is a read-only reference generated from runtime constants.

### Cleanup authorization and retries (v0.4)

Scheduled import checks log `CHECK import` at INFO with candidate and matched-hash
counts. These counts are diagnostic only; full per-video evidence and grace still
govern deletion. Keep the default 60-second check interval. Completed-video
acceptance must not claim that an import is missing before checking history.

Imported journal records bypass Arr queue matching and blocklisting in every
phase, including legacy `match`/`arr` records. Before each deletion attempt,
including `verify` retries after restart, recheck completion metadata, settle
delay, current selected files, media readability/validity, history lookback,
all-video import evidence, and import grace. Missing/ambiguous evidence retains
the download. A missing torrent clears an imported record only in `verify`,
after a recorded delete request and independent absence verification of all saved
download names on unchanged mapped roots. Rejection HTTP 404 is not proof of blocklisting;
retain the download and journal for manual review. Keep tests asserting both
the order and absence of destructive calls. The previous v0.3.1 warning that
all imported records went through blocklisting was incorrect: new imported
records already started at `delete`; v0.4 adds explicit isolation for every phase.

## Download directories and file-name suffixes

User's qBittorrent setup:

    /downloads/incomplete/  -- actively downloading files; often *.mkv.!qB
    /downloads/complete/   -- operator's corrected final location

The host final directory is `/mnt/downloads/complete`; the operator sets
`QBIT_COMPLETE_DIR=/downloads/complete` in the host `.env`. Repository defaults
use the same final-directory name; never silently rewrite an
existing installation's environment or infer the final directory from its title.

qBittorrent's Append .!qB extension to incomplete files should remain enabled. The qBittorrent API generally exposes original filenames; normalized_name also strips an optional trailing .!qB for metadata classification. Thus fake.exe.!qB remains detectable as executable. NEVER ffprobe an incomplete .!qB file; wait for qBittorrent to finish, rename and move it.

DOWNLOADS_HOST_PATH is the host parent containing BOTH complete and incomplete. Compose mounts it read-only at /downloads within media-manager. QBIT_DOWNLOAD_ROOT, QBIT_COMPLETE_DIR and QBIT_INCOMPLETE_DIR describe the paths seen by qBittorrent; GUARD_DOWNLOAD_ROOT describes the mount path inside media-manager. These can differ when services use different internal path mappings.

Always calculate mapped paths relative to the trusted qBittorrent root. Reject unsafe path traversal, symlink escapes and directories outside the expected completed root. Distinguish save_path/content_path from download_path: download_path may still refer to the configured temporary directory after completion. Missing completed files during a move are a defer/retry condition.

## Network, API and authentication

QBIT_URL, SONARR_URL and RADARR_URL must be addresses reachable FROM THE GUARD CONTAINER, not merely host browser addresses. Linux Docker Compose maps host.docker.internal to the host gateway; Docker service names such as radarr:7878 work only when containers share a network. Use the actual published ports and any configured URL base.

Qbit login sends POST /api/v2/auth/login and maintains a cookie jar. Older qBittorrent releases respond HTTP 200 with Ok.; qBittorrent 5.2+ can respond HTTP 204 with an empty body. The v0.3.1 implementation accepts both, verifies the authenticated session with GET /api/v2/app/version, and uses the cookie jar for SID/QBT_SID_* cookies. Never treat HTTP 200 with arbitrary empty content as authentication success. Do not print passwords or API keys.

Sonarr/Radarr use X-Api-Key header with /api/v3 paths. History pagination parameters are valid for Radarr and Sonarr. Keep API timestamps and internal comparisons in UTC/epoch time; render operator-facing times in Eastern Time. Do not assume API history is complete if pages fail or are truncated. A missing, ambiguous or unmatchable history record means preserve the torrent.

### Observed issue: HTTP 400 Invalid Hostname from Radarr history

An earlier operator report described successful qBittorrent authentication and ffprobe followed by HTTP 400 at a Radarr history request returning an HTML page starting Bad Request - Invalid Hostname. This may indicate Windows HTTP.sys or an upstream gateway rather than Radarr; the source must be verified. Verify RADARR_URL points to the right service, IP, port, hostname and HTTP Host binding; look for a reverse proxy, IIS/HTTP.sys, WAF or environment HTTP_PROXY/HTTPS_PROXY settings used by urllib. Run GET /api/v3/system/status from INSIDE the guard container with X-Api-Key, inspect HTTP status/Server/Content-Type, and compare direct/no-proxy versus configured path. If history returns an error, preserve downloads. Do not bypass API errors by assuming an import or deleting anyway.

## Security, storage, persistence and permissions

The current compose.yaml maps:

    ${STATE_HOST_PATH:-/config/torrent-guard}:/state
    host download root:/downloads:ro

The host /config/torrent-guard tree stores the SQLite journal and rotating audit logs: /state/torrent-guard.sqlite3, /state/torrent-guard.log and rotated backups. The image defaults to UID/GID 1000:1000; Compose uses `GUARD_UID`/`GUARD_GID`
(default 1000 each) via `user:`. Use non-root numeric IDs matching download
ownership. Python does not switch users or perform privileged ownership changes.
Its /state directory must permit file creation, renaming and writing. Example host setup:

    sudo install -d -o 1000 -g 1000 -m 750 /config/torrent-guard

Permissions on individual log files alone are insufficient: log rotation and SQLite need write permission on the directory. Check ownership, ACLs, volume RW flag, NFS UID mapping, SELinux and filesystem mount options before reducing security. Never use world-writable state directories as the normal fix.

The main download bind mount remains read-only. qBittorrent `deleteFiles=true`
is the primary deletion mechanism. Optional local fallback uses only the completed
root supplied by compose.cleanup.yaml, saved file evidence, a 120-second settle
interval, current import authorization and fresh client ownership checks. Read
docs/deletion-verification.md before changes. Never sweep directories, use rmtree,
follow symlinks, delete unknown/replaced files, or grant write access to a library.
Persist manifests before API deletion and quarantine paths before rename. Only
report CLEANED after all recorded names are independently absent. Missing mounts,
permission errors and legacy missing-torrent records without manifests remain
pending. Preserve deletion_evidence/deletion_audit tables during upgrades.

Keep .env (qBittorrent password, Arr keys), state DB and logs outside version control. Logs contain download titles and paths; do not copy API keys into AGENTS, tests or issue templates. Retain restricted container privileges. Do not require Docker socket or root. Do not delete /state, use docker compose down -v, or auto-reinitialize existing journals during upgrades. When migrating a named Docker volume to a bind mount, data is not copied automatically.

The optional maintenance command is installed separately on OMV and the Docker
host. OMV runs SnapRAID; the restricted forced-command agent controls only the
two named Docker containers. This grants Guard neither root nor Docker/SSH
access. Keep job control outside HTTP routes and Guard's daemon.

## Configuration and operational controls

Compose-only identity controls: `GUARD_UID`, `GUARD_GID` (default `1000`).
Changing these requires container recreation and host state ownership migration
while stopped; see INSTALL_SUPPLEMENT.md. Keep the image non-root, mounts restricted and
existing journals intact. qBittorrent API deletion uses qBittorrent's own process
identity, not Guard's identity.

Compose-only STATE_HOST_PATH preserves the existing state bind during upgrades.

Key variables: QBIT_URL/USERNAME/PASSWORD, SONARR_URL/API_KEY/CATEGORY/TAG, RADARR_URL/API_KEY/CATEGORY/TAG, DOWNLOADS_HOST_PATH, QBIT_DOWNLOAD_ROOT, GUARD_DOWNLOAD_ROOT, QBIT_COMPLETE_DIR, QBIT_INCOMPLETE_DIR, VERIFY_VIDEO_CONTENT, COMPLETED_SETTLE_SECONDS, FFPROBE_TIMEOUT_SECONDS, POLL_SECONDS, MAX_AGE_HOURS, REJECT_NO_VIDEO, IMPORT_GRACE_MINUTES, IMPORT_CHECK_SECONDS, HISTORY_LOOKBACK_DAYS, DRY_RUN, STATE_DB, LOG_FILE, LOG_LEVEL, LOG_MAX_BYTES, LOG_BACKUP_COUNT, LOG_COLOR, HEALTHCHECK_MAX_AGE_SECONDS, STATUS_ENABLED, STATUS_PORT, STATUS_ALLOWED_CLIENTS, STATUS_PUBLIC_ORIGIN, ORPHAN_CLEANUP, and Compose-only STATUS_BIND_ADDRESS/STATUS_HOST_PORT.

### Monitoring contract

The v1.7 web page replaces `--status`. Nginx supplies authentication and TLS;
only explicit TCP peer IPs/CIDRs may access the fixed routes. Never trust forwarded
headers for this allowlist. GET/HEAD serve status; POST `/api/forget` only queues
archive-only bookkeeping after same-origin, action-token and revision checks.
The polling thread alone archives records after a fresh client-absence check.
Automatic retirement additionally requires all saved file/quarantine names absent
on unchanged readable roots. Neither path authorizes file deletion or reports
CLEANED. Both operate in dry run; captured observations and audit archives persist.
Read [record retirement](docs/record-retirement.md) and [status workflow](docs/status-web.md).
`STATUS_PUBLIC_ORIGIN` optionally sets the exact external browser origin behind
TLS/Host-rewriting proxies; retain peer-IP allowlisting, action tokens and no
CORS grants. Never infer it from forwarded headers. Origin and token failures
must have distinct actionable errors. Successful archival removes the stale
same-poll torrent snapshot so later validation cannot recreate the record.
`record_checks` keeps read-only retirement diagnostics outside confirmation
revisions; preserve them in archives and explain blocked absence checks in the UI.
Already-requested deletion verification may finish on confirmed absence without
old backoff, but this retirement path must never authorize local unlink.

Browser reads never initiate probes or cleanup. They read current bookkeeping
alongside cached diagnostics. Diagnostics run in an isolated subprocess off the
polling thread; only completed Guard polls advance liveness. Preserve v1.6
monitoring history and all historical deletion audits.

Additional cleanup controls are `CLEANUP_LEFTOVERS` (default false),
`DELETE_SETTLE_SECONDS` (default 120, minimum 30), and the Compose-only
`CLEANUP_COMPLETE_HOST_PATH`. `compose.cleanup.yaml` explicitly enables fallback.
Its read/write alias must identify the same completed root as the read-only
mapping; the application checks device/inode identity before writing.
Log effective cleanup settings at startup. Pending-file warnings must identify
whether automatic cleanup is disabled, its settle deadline, or files remain
after an attempt. Never recommend deleting the journal to retry leftovers;
recreating with the explicit cleanup override resumes existing evidence.
Without the independent v1.9 orphan override, incomplete-directory leftovers do not prevent authorized completed-root cleanup
in the same manifest. Keep them pending with a manual-recovery diagnostic;
do not repeatedly attempt local removal outside the writable completed root.
Verification still checks every saved path before marking the operation clean.

Cleanup API/safety-check exceptions and repeated visible-client deletion attempts
use additive `cleanup_retry` state: 60/120/240/480/900-second capped automatic
backoff, restored after restart and cleared with successful deletion verification.
Keep filesystem holds independent; neither deadline bypasses the other. Ordinary
dry-run polling must not advance cleanup retries; record archival may clear active
rows after audit preservation. Cache failed ownership checks only within
one poll; refresh successful ownership checks before each cleanup operation.
Operator logs identify download names and actual API/saved paths, not infohashes.
Use saved manifests and journal names after the client forgets a torrent; never
guess deletion targets from titles. When another torrent's metadata blocks
cleanup, include its name/location as well as the cleanup target. HTTP error
endpoints omit query strings. See the deletion guide for retry troubleshooting.

An empty file list from a zero-data `queuedDL`, `metaDL` or `forcedMetaDL` torrent is an expected wait:
require explicit numeric zero `progress`, `downloaded` and `completed`, and a
nonpositive `completion_on`. Do not require its directories to exist. During
ownership scans only this narrow case can skip unavailable metadata, and never
while that torrent has an unresolved filesystem hold. Keep its reported content
path reserved against overlapping cleanup, and always check a known file list.
Missing counters, malformed/API failures and previously downloaded data remain
inconclusive. Refresh state each scan; starting or resuming ends this exception.

`LOG_COLOR=always` is the default for live Docker logs; `auto` requires a TTY
and `never` disables colors. Keep the persistent audit file plain text, escape
external terminal control characters in both outputs, and preserve readable
decision labels without color. Use the approved palette linked above: bright ANSI 92/96/93/91/95 for success/activity/waiting/errors/dry runs. The SSH viewer colors headings only, sanitizes external controls and preserves details without API or journal access. Keep it standard-library-only and read-only; document host and container commands in INSTALL_SUPPLEMENT.md.

The daemon writes `/tmp/torrent-guard-heartbeat` atomically using monotonic time
only after `Guard.poll()` returns, including idle and dry-run polls. Clear the
marker at startup. Never refresh it from a background timer or healthcheck:
that would conceal stalled processing. Log HEARTBEAT at DEBUG at most once per
60 seconds after completed polls. At the same interval, log INFO STATUS with only
numeric pending_deletion, verifying_deletion, waiting_for_import, import_grace,
metadata_waits, filesystem_holds and cleanup_retries counters. Import counters
reflect the last observed evidence; retry/verification counts overlap pending
work. The periodic INFO STATUS log uses existing observations only; background web diagnostics perform independent read-only API checks. The Dockerfile invokes
`python /app/guard.py --healthcheck` every 30 seconds (5-second timeout,
60-second startup grace, 3 retries). The healthcheck CLI must bypass credentials, logging and web initialization and remain read-only. Freshness defaults to 300 seconds via
`HEALTHCHECK_MAX_AGE_SECONDS`; document tuning for long polls. Handled Arr or
per-torrent failures may coexist with healthy polling; health is not dependency
readiness or proof of deletion. Unhealthy status alone does not trigger a Docker
restart. See INSTALL_SUPPLEMENT.md for monitoring commands and operational limits.

DRY_RUN=true means no stop, Arr blocklist or payload deletion. Verified record retirement, explicit archive-only requests, path observations and their audit bookkeeping may persist during dry run; ordinary cleanup scheduling/phase advancement and retry updates remain disabled. Changing environment values requires container recreation, not merely restart:

    docker compose up -d --force-recreate

Rebuild after code changes:

    docker compose up -d --build --force-recreate

Inspect logs:

    docker compose logs -f media-manager
    docker compose exec media-manager tail -n 100 /state/torrent-guard.log

Treat docker compose config output as possibly containing secrets; sanitize before posting logs. For stuck pending records, inspect journal phases (match, arr, delete, verify) and remote state, not just repeat deletion commands.

## Coding, testing and release requirements

- Read the affected function and relevant tests before edits. Keep changes small and use standard-library Python unless new dependencies are justified.
- Preserve dry-run guarantees, cross-Arr category/tag isolation, defer-vs-reject distinction and explicit deletion with data through the qBittorrent API.
- Test fail-closed behavior on unreachable Arr APIs, incomplete/late move, malformed paths, unknown file types, repeated HTTP errors, journal restarts, and multi-episode partial imports. Assert the ORDER and ABSENCE of destructive calls as well as expected calls.
- Run: python3 -m unittest discover -s tests -v
- Run: python3 -m py_compile guard.py deletion.py records.py orphans.py maintenance.py status_report.py status_web.py scripts/release_notes.py scripts/watch_logs.py
- Run: python3 -m py_compile scripts/maintenance_install.py scripts/install_maintenance_omv.py scripts/install_maintenance_docker.py
- Run: python3 -m py_compile torrent_guard_array.py snapraid_guarded.py scripts/guarded_adapter.py scripts/guarded_install.py
- Run: python3 -m py_compile scripts/maintenance_uninstall.py scripts/uninstall_maintenance_omv.py scripts/uninstall_maintenance_docker.py
- Run: python3 -m py_compile install.py scripts/host_setup.py scripts/app_install.py scripts/enroll_maintenance_key.py scripts/install_prompts.py
- Run: python3 scripts/release_notes.py (validates version consistency and changelog structure without publishing).
- Run: docker compose config using safe dummy .env values when appropriate; NEVER commit secrets.
- Update README, INSTALL.md and .env.example as appropriate when operator-facing flags or behavior change. Document state migrations and safety impact.
- For app releases, update guard.py VERSION, VERSION file, compose.yaml image tag and CHANGELOG.md together. New versions use three parts (`5.7.0`). Changelog headings use `## X.Y.Z - MM.DD.YYYY` without brackets and each version has Added, Changed and Fixed sections. Preserve historical version spellings such as `0.3.1`. The GitHub release workflow extracts only that version's changelog entry and triggers on VERSION changes to main; manual dispatch also requires main. Docs-only commits normally need no version bump.
- API tests use mocks; deletion tests also use actual temporary files and SQLite. Never claim they verify live qBittorrent/Radarr/Sonarr behavior or production data deletion. Review a dry run and disposable-download test on the actual media server after a destructive-flow change.

## Non-goals and immutable safety rules

Outside the explicitly approved OMV library worker, do not delete main library files or add filesystem write access to libraries or the download parent; do not bypass the opt-in cleanup restrictions (completed evidence fallback or the four v1.9 orphan scopes); do not disable or silently bypass import verification; do not blocklist good imports; do not manage torrents belonging to unrelated qBittorrent categories; do not claim checksum, full decoding or malware safety from ffprobe; do not silently swallow operational errors.

Conservative retention is preferable to irreversible data loss.

Filesystem failures take precedence over metadata classification and pending
cleanup. Persist unresolved holds in filesystem_retry and invalidate cached
completed-media acceptance. Retry at 30/60/120/240/300 seconds without sleeping
inside the poll loop; restart or completion-state changes must not bypass a hold.
Clear it only after actual filesystem checks recover. Dry-run stores new retry
state only in memory for ordinary retry updates; verified or explicit record archival may clear active rows after audit preservation.
Use DEFER validation for ESTALE and other unresolved resolution/stat/open/read
failures. ffprobe I/O failures and malformed output are inconclusive; a failed
probe permits rejection only when access remains readable and the result does
not report an I/O problem. Check all tracked paths before destructive calls,
including incomplete metadata-based rejections and pending retries. See the
filesystem recovery guide for testing and operational limitations.

### v1.1 deletion authorization

Revalidate current rejection rules before pending stop/blocklist/delete actions,
and again against freshly fetched files immediately before API deletion. A saved
rejection reason alone is not authorization. Dangerous extensions, configured
no-video classification, or settled completed media with a conclusive invalid
probe remain rejection evidence. Unknown, recovered, incomplete or unreadable
media is retained. Check current import history against the exact snapshot file
list immediately before imported deletion. Include category/tags in the final
torrent-change check. Local rejected leftovers also require bad-release evidence
from their identity-protected saved files; inconclusive legacy records stay pending.
Verified zero-payload metadata timeout removal remains unchanged and never
authorizes filesystem deletion.

### v1.3 NFS quarantine compatibility

Read docs/deletion-verification.md, including NFS rename compatibility, before
changing fallback behavior. Try renameat2(RENAME_NOREPLACE) first. Only EINVAL,
EOPNOTSUPP and ENOSYS permit standard atomic rename into the journaled quarantine,
after verifying it is empty, owner-only and owned by the runtime user. Preserve
root/directory identity and attachment checks, import/rejection authorization,
post-capture file identity checks and interrupted-unlink recovery. Reopen the identity-matched quarantine for a fresh listing before fallback;
independently reject an existing `payload`, including a dangling symlink, even
when listing is empty. Old overlay directory descriptors may have stale views.
Never use a
direct unlink of the original download name, or fallback on access, I/O, ESTALE,
EXDEV or EEXIST errors. The operational threat boundary excludes concurrent
quarantine changes by other processes with Guard's UID or root; document this
explicitly. Tests must cover unsupported flags, changed captured objects, occupied
or shared destinations, operational errors and persisted-quarantine recovery.
Filesystem DEFER logs include the effective Eastern retry_at after both independent
hold deadlines; this is reporting only and must not bypass or rewrite holds.

### Eastern Time presentation (v1.3)

All new console/audit headers and operator-facing deadlines use display_time()
with ZoneInfo("America/New_York"). Show EST-0500 or EDT-0400 for the actual
instant, including repeated hours. Never use a fixed EST offset or change
internal epoch/monotonic values, UTC API parsing, retry storage or grace math.
The image installs OS tzdata and sets TZ=America/New_York. The SSH viewer
preserves the explicit zone/offset and still reads historical unzoned log lines;
never guess or rewrite historical timestamps. Keep daylight-saving boundary
and grace-duration tests when changing time presentation.

### Scoped drive capability probes

The parent `/downloads` mapping remains read-only. Background diagnostics test
read/create/write/fsync/readback/delete and independent probe absence through
all four `compose.orphans.yaml` cleanup aliases after matching their read-only
mapped directory identity. Missing aliases or permissions fail visibly and
explain the needed override/recreation. Never test-delete media, sweep probe
leftovers, follow symlinks, write to a library or broaden parent permissions.
Keep probe isolation/timeouts and the same-UID/root concurrency limitation.

### Monitoring pagination and issue window (v2.0)

Keep at most 100 recent emitted decisions within 30 days, five rows per page. First/Backward/
Forward/Last only navigate cached browser data; preserve valid page selection
on refresh and clamp it when fewer rows remain. Backend and browser both enforce
the last-24-hour warning/error display window, excluding future events without
changing rolling metrics or private audit retention. Follow docs/status-web.md
and reuse the approved palette and spacing; browser-test all navigation states.

### Dashboard presentation (v3.5)

The visible web identity is Media Manager / Download Protection & Media Management;
repository, container, logger and HTTP identities stay media-manager. Use Download
Removal Rules for the policy panel. Pre-sync scan display omits equal/zero counts
and renders capitalized labels on separate lines; do not alter policy evidence.
Group Drive access only by filesystem identity from the exact opened probe
(st_dev), never matching capacities or path names. Keep every independent scope
probe and failure; show capacity once, using minimum observed free/total values.
Unknown identity remains separate; grouping cannot authorize operations. Read
[status workflow](docs/status-web.md#dashboard-refinements-v35) and run
`tests/test_status_v35.py` plus root checks. Native warning/error disclosures start
closed, retain expansion across refresh and keep ten groups per page. Only recent
downloads use five per page. Enforce the inclusive 30-day window and exclude future
activity in backend/browser; prune only the monitoring activity table, never audits.

### Warning cards and quarantine diagnostics (v2.2)

Use the approved palette. Render ten warning/error groups per page with
First/Backward/Forward/Last and preserve/clamp page selection on refresh.
Retain 1,000 events per severity; group exact repeated messages only within the
last 24 hours and return at most 100 warning plus 100 error groups. Rolling
counters count emitted events, including repeats; do not rewrite old metrics.
Structured cards show category, filename, reason, retry and recovery ID using
textContent, without full filesystem paths. Full audit evidence stays intact.
Quarantine mismatches remain warnings and keep all identity/unlink gates.
Reporting which identity fields changed must not authorize cleanup. Routine
delete requests, successful cleanup attempts and dry-run previews use INFO.
v2.5 also reports ordinary rejection candidates, deletion settle waits and
successful NFS rename compatibility as INFO. Routine orphan scans are DEBUG.
Persist orphan incident notification state in the additive `orphan_failures`
table; warn once per changed blocking failure, clear after recovery/disappearance,
and keep retries and saved root/quarantine identity gates unchanged. Dry-run
incident updates remain memory-only. Normal concurrent import disappearance is
silent only after independent same-root saved-name absence verification.
Empty orphan child directories have `kind=directory` candidate manifests and
their own 15-minute observation timer. Preserve all four scope roots; recheck
ownership, root/directory identity, attachment and emptiness before `rmdir`.
Never recursively remove directories. Only a successfully verified file's own
empty, identity-matched owner-only quarantine may be retired; never sweep old
or foreign quarantines. Keep active orphan incidents visible in cached journal
details even when the original warning ages out of the 24-hour window.
Pagination labels distinguish groups from repeated events and explain single-page
states. Disabled page buttons must not use a waiting cursor; refresh may.

### Backup/array writer exclusion

The bundled guarded engine and recognized legacy adapter share `media-array.lock`
in the retained private array-history directory. The OMV USB worker inherits this
lock along with the coordinator and standalone locks until exit.
Read-only gates/watchers remain independent. Preserve and test the original limits,
exact adapter recognition, busy-lock refusal and inode/process ownership. Never
let status-publication failure prevent otherwise safe restoration; its observations
are best effort and do not authorize work. Failed migration can persist validated
registration disabled to permit explicit legacy SMART incident acknowledgement.

### USB power and monthly verification (v3.0)

Follow [power management](docs/media-backup-power.md). Use the registered UUID,
verified whole-disk by-id alias and explicit bridge type; exclude OS and guarded
production data/parity backing devices before power/mount changes. New sessions
freeze power policy and monthly scheduling. Monday verification follows the first
successful scheduled backup with a private immutable inventory and a separate
verification-only worker/app hold/power cycle. Explicit legacy after-backup mode
and already active plans retain combined behavior; manual runs do not consume slots.
Persist phase intent/results and never reinterpret an overrun using today's date.

Save USB/local reports and final SMART before reaping; only the parent may finish
normal unmount/standby after confirmed exit. Busy/unresponsive/uncertain USB state
withholds standby, not a safe production restoration or a valid backup result.
Recovery preserves success only with durable matching report and successful
worker-exit evidence; interrupted power cleanup remains explicitly unverified.
Pass inherited lock descriptors into external commands so kernel-blocked children
cannot outlive exclusion. No force/lazy unmount, deep sleep, reset or USB removal.
Daily full SMART queries need the same non-waking guard as power probes. Preserve
measurements/baselines when no sample was taken; cache unsupported capabilities,
warn once per changed monitoring incident and keep browser reads hardware-free.
The master OMV installer may install missing disk utilities; it never probes power
or automatically spins down during install/migration. Legacy installers stay strict.

### v3.7 host CLI and dashboard

The canonical installed command is `/usr/local/sbin/media-maintenance`. Master
setup validates the legacy root-owned executable, installs the new complete bundle,
migrates exact managed forced-SSH/sudo, OMV tick and monitor cron references, then
removes the old executable only after successful local setup. Preserve config,
keys, state and lock paths. Refuse unrecognized files, custom schedules and duplicate
coordinators. Legacy verify-only installers direct old deployments to master setup.
Process/uninstall checks recognize both command names. Upgrade media first then OMV
outside maintenance. See [CLI upgrade](docs/rename-upgrade.md#v37-maintenance-command).

Scheduled tasks is a native closed-by-default disclosure; refresh preserves its
state. The USB SMART tile uses the newest cached report measurement, including
independent health checks, never power-state timestamps or a new probe. A newer
failed/unavailable reading cannot fall back to an older Good. Keep Unknown neutral,
show observation time, and reuse array tints. Hide unavailable percentage and ETA
fields; retain measured zero. Validate browser interactions and host migration tests.

### Bundled guarded SnapRAID workflow

For v5.1 [post-sync changes](docs/maintenance.md#files-changed-after-sync),
only a fresh bundled diff within limits after successful sync may cancel
scrub before launch. Keep the audit open. Validate and persist `scrub_deferred`
atomically with the cancelled scrub. Never infer this outcome from a script
exit, log text, an interrupted job or an operator cancellation. Preserve
scheduled USB work, SMART, integrity and restoration gates, the last successful
scrub and normal scheduling. Test restarts and lost acknowledgements.

Read [registered guarded workflow](docs/guarded-snapraid.md) before changing
`snapraid_guarded.py`, `scripts/guarded_install.py` or the three executable
`scripts/snapraid-guarded*` wrappers. These are installed by master OMV setup;
there is no external script prerequisite. Native SnapRAID, initialized parity/
content and the system configuration remain prerequisites. Configuration lives
in root-owned mode-0600 `/etc/media-manager-snapraid.json`. Preserve UUIDs,
scrub settings and saved policy values on disk. Accept registrations with legacy
`added` and `moved` limits. The bundled gate reports five effective limits, with
`removed` fixed at 100 even when the saved value differs. Report all diff counts.
`scripts/templates/legacy-snapraid-guarded.sh` contains synthetic
identities for exact normalized migration recognition only; never execute/install
it or replace unknown operator code. Archive all originals privately first.

The coordinator's sync gate and sync share one in-process `Workflow` and stable
native/array locks. Keep locks through catch-up planning and scrub; children inherit
them. Retain a fresh pre-scrub diff and immediate mount/threshold checks. Release
only after synchronous work ends, before USB/SMART/restore phases. Kernel-blocked
children retain locks. No persisted or independently collected gate authorizes a
new sync. Reuse verified post-sync/post-scrub status only within that invocation
for coverage/alerts; clear on failure/restart. Standalone scrub/retry collects its
own pre-status. Legacy workflows retain the original separate check-sync path.

Run `tests/test_bundled_snapraid.py`, adapter, array, maintenance, catch-up,
notification, watcher, backup and installer tests plus the full root checks.
Fixtures verify process ordering, mount/metadata refusal and inherited lock FDs,
not real array operations. Master setup must never sync/scrub or initialize media.
Uninstall removes exact bundled wrappers/engine, preserving private registration,
archived originals and all native array configuration/content/parity.

### Trusted OMV native configuration aliases

`read_snapraid_config` in `snapraid_guarded.py` is the only config reader that
follows symlinks. Use it in guarded setup/preflight and array discovery. Anchor
traversal to directory descriptors; require root-owned links, root-owned parents
without group/other writes, and a regular protected target. Bound traversal,
symlink count and file size. Ignore link mode bits; preserve native files/links.
Do not relax `Installer.info` or `private_file` for registrations/executables.
Use the canonical target for native commands and refuse target changes within a
workflow. `root` is an installer fixture root, never a CLI/environment override.
Run `tests/test_snapraid_config_links.py`, bundled workflow, watcher and full tests.

### Monthly verification on Monday

Read [Monday verification](docs/media-backup.md#monthly-verification-on-the-following-monday)
and `media_backup_verification.py`. Default monthly `weekday` is `monday`; explicit
`after_backup` supports old combined behavior. Preserve active snapshots. A source
backup failure must not consume verification; reserve only after successful worker
exit/report and a matching private immutable inventory. Persist original source
backup slot, monthly slot, due Monday and inventory session ID. Never reinterpret
overruns with today's date, run a missed Monday late, or let manual backup consume
an automatic slot. Retain terminal verification failure until explicit retry.

Monday uses the existing coordinated USB phase with `operation=verify`, after all
SnapRAID jobs/health. It must never sync/copy/delete/evict or query later library
inventories. Compare only against the saved USB inventory; optional hashes use
Thursday references. Inventories are mode-0600 host-local SQLite under private
state, bound to UUID/session/date, and never authorize deletion. Reject changed
post-sync inventories, malformed/missing/replaced baselines and unsafe paths.
Private reports remain separate (`last-verify` versus `last-run`/`last-success`).
Preserve PID/lock/SMART/thermal gates, report-before-reap-before-standby ordering,
and source/production health before restoration. Retry/recovery must retain both
operation and exact baseline; an uncertain worker never permits restoration.

Update helper bundle definitions, syntax checks and uninstaller with the seventh
backup sidecar. Only fixed dates, flags and report measurements may be published;
never expose inventory IDs or paths. Upgrade both helpers outside active work.
Run `tests/test_monthly_monday.py`, backup/power/installed/maintenance/schedule tests,
all root checks and desktop/mobile schedule rendering checks.

## Independent USB telemetry (v4.0)

`media-maintenance backup-observe` runs every minute from the dedicated
`/etc/cron.d/media-manager-usb-status`, with a private independent lock under
`/var/lib/media-manager-usb-status`. It observes enabled managed USB drives
independently of viewer demand or SSH availability. The optional passive mode
checks the visible-tab lease before probing. It publishes bounded `backup_observation` telemetry
through restricted SSH. The nonce acknowledges delivery only; no session, Docker
inspection, job authorization or maintenance state change is permitted. The media
agent writes `media-backup-status.json` beside its safety marker. Dashboard reads
merge the newest telemetry without changing the marker's active flag, including
when that marker is missing or malformed. Setup/removal acquire the observer lock.
`live_observation` reads kernel mounts and the explicit non-waking SMART power
query only; it never writes the worker power journal or uses fallback commands.
Unattended standby requires independent positive awake, unmounted and idle
observations, maintenance/backup/array locks, and an exclusive kernel device
claim. Keep that claim inherited by power commands and recheck idle conditions
before each request. Never auto-unmount or operate on unknown evidence. Preserve
the bounded private wake ledger and distinguish observed raw holders from cause.
Read [standby watch](docs/media-backup-power.md#standby-watch-outside-backup-jobs-49)
and run `tests/test_usb_idle_watch.py` with the existing power and observer tests.
The UI labels observations older than 150 seconds as last-known/unverified.
Keep drive labels and status on two compact rows; USB timestamps belong below
the tiles, and long drive labels retain their full text in a title attribute. All
USB and array tiles share compact two-row dimensions; example reports are separate labeled
disclosures, never backend state. Keep the approved navy/cyan palette.

Visible dashboard tabs attach bounded `X-Media-Manager-Viewer` and
`X-Media-Manager-Visible` headers to normal `/api/status` GET refreshes every ten
seconds. Hide/pagehide sends a best-effort HEAD with visibility zero; missing tabs
expire after 45 seconds. Keep at most 64 opaque IDs in memory. Actual peer-IP
checks still apply; custom headers plus no CORS grants and Fetch Metadata checks
protect this telemetry-only demand hint without relying on a proxy-rewritten Host.
GET/HEAD handlers update memory only; a background publisher batches the aggregate
lease every five seconds and exposes fixed health flags for UI diagnostics.
Never query devices or SSH in HTTP handlers. Keep legacy `/api/usb-viewing` POST
and archive POST origin/token checks strict. Test real Host-rewriting Nginx where
available (`tests/test_status_proxy.py`) and visible/hidden multi-tab browser flows.
The restricted root `backup_interest`
verb only reads the bounded nofollow aggregate hint; invalid/missing/expired data
withholds viewer-gated observation. OMV records one attempt per calendar minute under its existing
observer lock. Preserve that root-only last-attempt.json across upgrades.
General maintenance publication timestamps must not supersede a newer actual USB
observation. Prefer power data by its own observed_at/updated_at, independently
of the surrounding report's publication time. Later lifecycle observations win.
Live USB power telemetry uses plain `smartctl -n standby -d TYPE DEVICE`, with
the registered whole-disk by-id alias checked against the current UUID parent
before and after the command. Require explicit native mode text and matching
default exit codes (standby 2, active/idle 0); an exit code alone is inconclusive.
Never suppress live retries because the lifecycle cached an unsupported JSON
probe. Lifecycle and required SMART probes retain `-j=o`, custom statuses and
private capability history. Never add full SMART/autodetection/wake fallbacks.
Run `tests/test_usb_viewing.py`, observation, power, status, installed-helper and
installer tests, plus the full suite and foreground/background browser checks.

The polling-card free-space indicator after uptime uses only the original cached
`Downloads mapping / free space` observation (the operator confirms this is the
media array filesystem), with binary TiB/GiB units shared with Drive access and the format `Media Array: 3.2 TiB Free`. Never sum duplicate cleanup
aliases or fall back to state/USB storage. Preserve zero, unavailable and stale
states; header refreshes must not launch storage queries.

Startup grace regressions are in `tests/test_startup_grace.py`: use virtual time
with real journals and Guard polling. Older maintenance fixture suites stub only
`Coordinator.wait_for_startup` so their script-duration clocks stay independent;
they must not sleep a real minute. Cover local/restricted-agent retries, lost finish
acknowledgements, original stopped states, changed/missing start identities and
reboots. The container never receives Docker or SSH access for this grace period.

## USB capacity shortfall estimates (v4.1)

`media_backup.remaining_capacity` replays the existing shared `copy_order` over
both cached source/destination inventories after capacity omissions. Include
unattempted TV work, allocation rounding, per-copy headroom, staging scratch and
the desired reserve; credit only existing same-path reclaimable blocks, never
future cleanup/eviction. This is numeric reporting only and never authorizes a
copy/delete or changes `fits`/capacity policy. `Progress.publish` saves the bounded
`capacity_shortfall` object on OMV; terminal reports/summaries and restricted
status retain its numeric remaining-files/data/additional/reserve/scratch fields.
No filenames or inventory paths cross this channel, and HTTP/status reads never
query USB or recompute inventories. Legacy reports omit the estimate until a new
backup observes capacity omissions. Run tests/test_backup_capacity.py, backup
engine/control/power/protocol tests and the full release checks.

## Viewer-gated array space (v4.1 rerelease)

`status_web.MediaArraySpaceCache` shares the existing 45-second visible-tab lease
with the USB observer. Its independent thread wakes on calendar minutes, attempts
at most once per minute and runs only a bounded `status_report.py --space` child.
The child uses the configured GUARD_DOWNLOAD_ROOT and descriptor-based nofollow
`fstatvfs`; no API, directory writes or new credentials. HTTP only reads this cache.
Preserve last values and mark their independent freshness, including query errors.
Normal daemon diagnostics use `--collect-no-download-space`: retain capability
checks but skip download/cleanup-alias capacity reads. State checks remain intact.
Reuse cached capacity in Drive access without mutating the diagnostic snapshot;
never silently substitute state/USB capacity. Legacy manual --collect/--drive
retain their default behavior. Run tests/test_viewer_space.py, status/viewer
tests and full release checks. Explicit same-version reissues follow the guarded
tag/release replacement procedure in docs/releasing.md.

## Last-known live monitor display (v4.2)

Keep successful readings until replaced by another successful measurement. The
space cache persists bounded numeric observations in STATE_DB's parent as
`media-array-space.json`, bound to GUARD_DOWNLOAD_ROOT. OMV's independently locked
observer writes root-private `last-known.json`, bound to the registered USB UUID,
by-id device/type and method. Only its per-field values/timestamps cross in
`power_management.last_known`; raw power_state/mounted/connection evidence stays
unchanged and continues governing all safety decisions. Display caches never
authorize writes, wake/mount/standby or restoration. Uninstall recognizes only
the exact observer cache file; preserve normal app state caches during upgrades.

Free-space text uses a slightly darker color when old, with no visible stale
wording. USB power/mount tiles retain known values and tints with an accessible
small top-right exclamation badge; show Waiting before any known reading. SMART
classification stays independent. Track power and mount successful times
separately, never refreshing one from the other or from a failed query. Recompute
UI age without new requests during transport failures. Keep compact tile sizes.
Run tests/test_live_monitor_cache.py, viewer-space/USB/protocol tests and browser
checks for stale/failure/reload/recovery/offline presentation.


## Optional Lidarr maintenance and compact dashboard

Master media-host setup enrolls an exact `lidarr` container when present by adding
`containers: ["sonarr", "radarr", "lidarr"]` to the existing private agent config.
No arbitrary names, SSH verbs or Docker privileges are permitted. Legacy configs
without this field retain the two established writers; legacy verify-only setup
preserves an existing valid three-writer registration without enrolling new apps.
Master enrollment runs under idle setup locks and retains the configured status
path. Missing enrolled Lidarr must fail inspection rather than silently dropping it.
Uninstall accepts the same bounded registration. Active journals retain their
saved two/three-writer sets; new sessions snapshot every enrolled writer's identity,
policy and running state. Hold/status/restore use that snapshot. The full existing
startup grace includes Lidarr and retains fail-closed identity/restart checks.

`LIDARR_URL`/`LIDARR_API_KEY` are optional status-only settings, discovered from its
bound config.xml and published port or read using the shared hidden prompt guidance.
`status_report.lidarr_status_instance` validates this pair separately from Guard
routing; do not add Lidarr categories, tags, import checks or deletion authority.
Lidarr diagnostics use authenticated GET `/api/v1/system/status` in the existing
background collector, suppressed during maintenance. The container receives no
Docker/SSH access. API keys remain in private configuration and redacted output.

The five service cards have only name and status, with equal shorter spacing and
responsive columns. USB SMART is named USB in the array SMART grid, using the same
renderer, dimensions and actual health tints. Only USB power/mount stay in the
backup card. Retain latest-measurement precedence and neutral unknown results.
Run Lidarr, installer/uninstaller, remote maintenance, startup grace and status
regressions plus desktop/tablet/mobile browser checks and the full root suite.

## v4.6 guarded diagnostics and failed-hold helper repairs

Read [guarded recovery](docs/guarded-snapraid.md#v46-locks-diagnostics-and-held-helper-repair)
before changing lock validation, audit retention or `--repair-held-helpers`.
`guarded_lock()` retains the native `/run/lock/snapraid-guarded.lock` inode and
nonblocking nofollow/flock semantics. Only root-owned sticky `/run/lock` may have
group/other writes; private application lock directories remain strict. Never
chmod system directories or unlink/replace locks. Preserve inherited lock FDs.

`CoordinatorLog` opens a root-private daily audit before native lock/preflight,
with a protected array-state fallback. Record each check/result and filesystem
observations; never dump configuration, credentials, key contents or command
output. Only bounded controlled failure reasons cross the restricted array status
schema; the browser renders them as text using the existing navy/cyan palette.
Retain actual local audit paths in the private journal/alerts. Keep held ticks
quiet and failure notifications deduplicated. `log_retention_days` in guarded
registration defaults to 30; prune only exact generated owned regular log names.
Fallback logging never weakens operation-log permission/free-space checks.

Helper-only repair is explicit, under setup/journal/watcher/observer/backup/array
locks and OMV's native guarded lock, with processes/session rechecked. Require a
failed journal with no running jobs; the media agent also needs its matching active
failure marker. Preserve journals, saved container states, completed jobs, holds,
registrations and schedules byte-for-byte. No deployment, retry, container control
or array preflight during repair. Normal setup remains idle-only. Run
`tests/test_guarded_recovery.py`, `tests/test_host_setup_locks.py`, bundled/config-link,
notification, restricted-status and all root tests. Fixture checks do not validate
production disks or authorize host deployment.


Guard marker compatibility: `Coordinator.save()` publishes schema/active/detail,
updated_at and optional reports, not the private session ID. Held-helper repair
must match that actual projection with `matching_guard_marker()` before and under
locks; reject explicit conflicting sessions and recheck the private session.
Do not add a session requirement that existing writers cannot satisfy or rewrite
markers/journals during repair. Regression tests must use the real marker writer.

## v4.7 maintenance cancellation

Read [cancellation workflow](docs/maintenance-cancellation.md) before changing
`maintenance_cancel.py`, cancel CLI/agent verbs, dashboard control requests or
cancelled-result schemas. The root OMV transaction requires the journal, standalone
USB, native guarded and array exclusion locks, inherited by observation/SSH children.
Never signal workers from session cancellation; refuse active or unverifiable
workers. Require fresh registered production availability, error-free status and
complete healthy SMART. Out-of-sync parity alone may remain for the next sync.
Reuse the in-process locked preflight callback for SMART; never skip pre/post gates
or recursively acquire the same native lock through the standalone wrapper.

Preserve completed results, mark remaining jobs `cancelled`, and persist intent
before restoration. Only `cancel_finish` authorizes the existing original-state
agent restoration and full startup grace. Lost acknowledgements resume cancellation
without stopping/restarting restored apps. Retain terminal private history on both
hosts, date suppression, scrub policy, weekly obligations and immutable verification
baselines; deferred Monday eligibility never changes original manifest dates.

The approved navy/cyan dashboard queues only a bounded session/job-revision-bound
request. Preserve source/origin/CSRF/JSON checks and explicit confirmation. Guard
gets no SSH/Docker/device privileges. `cancel_request` reads the fixed spool only;
OMV performs all safety checks at the next tick. Old requests cannot apply to new
sessions. Cancelled results are never successful sync/scrub/backup observations.
Upgrade both helpers; after closing an old-version hold deploy the updated container.
Install/remove the cancellation sidecar with the complete helper bundle, and test
actual installed imports. Run cancellation, HTTP, startup-grace, array, backup,
scheduling, installed-helper and full root tests plus desktop/mobile browser checks.

Known cancellation safety failures latch a review hold; only a new explicit CLI
or dashboard attempt reopens those checks. Unrecorded interruptions and lost
restoration acknowledgements resume the saved transaction without running jobs.
