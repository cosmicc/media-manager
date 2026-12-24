# Changelog

Release dates use MM.DD.YYYY. Historical entries were migrated from the release
notes recorded in Git. Versions through 0.7 were prepared on 10.20.2026.

## 5.7.0 - 12.23.2026

### Added

- Optional OMV coordination for Trip Tracker 1.6.0 automatic backup cleanup.
  See [setup and lock verification](https://github.com/cosmicc/media-manager/blob/v5.7.0/docs/backup-retention.md).
  Keep Trip Tracker cleanup paused until enrolled and tested.

### Changed

- The OMV tick publishes short-lived idle approval after health and journal checks.
  Maintenance revokes approval before starting and guarded SnapRAID holds exclusion
  through the operation. Existing installations remain opted out.
- New releases use three numeric components. Historical versions remain valid.

### Fixed

- With coordination enabled, an overlapping backup cleanup must finish before
  guarded work starts. Interrupted work leaves deletion blocked until revalidated.

## 5.6 - 12.20.2026

### Added

- Screen every movie and TV torrent filename for `.exe`, including files
  qBittorrent marks as skipped. Show this rule in Download Removal Rules.

### Changed

- Recheck the file list on every eligible poll, including older incomplete
  downloads. Refresh ownership and rejection evidence before stopping and
  blocklisting. Existing save, dry-run and filesystem protections still apply.

### Fixed

- A playable video can no longer hide a skipped executable. Guard requests
  blocklisting and replacement from the owning Sonarr or Radarr instance
  before deleting the download. Video size alone never triggers rejection.

## 5.5 - 12.20.2026

### Added

- Show the data accessed, exact backlog before and after scrub, and newly
  verified positions in Pushover when SnapRAID supplies those measurements.

### Changed

- Use `-p new` for extra catch-up scrubs. Keep the registered percentage and
  age for Monday and standalone scrubs. Existing sessions retain their plans.

### Fixed

- Keep Monday's weekly scrub designation during catch-up. Count small verified
  reductions as progress even when the whole percentage stays unchanged.

## 5.4 - 12.14.2026

### Added

- Pause OMV library inventory at a checkpoint during upgrades. After success,
  immediately request a fresh scan that reuses saved playback checks.

### Changed

- Allow a verified 5.2 or 5.3 inventory-only playback preview to stop for
  the first upgrade. Update the OMV checkout with `git pull --ff-only`
  as its owner before running the old installer during an active preview.
  Uncommitted playback checks may repeat.

### Fixed

- Prevent a long library scan from blocking installer updates. Wait for
  playback and music read locks to drain and keep maintenance, backup,
  recovery and approval checks in force.

## 5.3 - 12.14.2026

### Added

- Allow Music Manager to read alongside movie and TV inventory and playback
  checks during both previews and enabled scans on enrolled OMV hosts.

### Changed

- Drain Music Manager reads before library changes and recheck the exclusive
  guards, storage and integrity. Repair-only runs retain exclusive access.
  Upgrade the media host first, then OMV after the old library worker yields.

### Fixed

- Prevent a read-only library scan from holding the exclusive SnapRAID lock
  and pausing Music Manager for the entire scan. Actual maintenance, backups,
  recovery holds and post-maintenance grace still block reads.

## 5.2 - 12.14.2026

### Added

- OMV `library-status` now reports whether the library worker is waiting,
  running, idle or in error, with the reason and last recorded progress.

### Changed

- Start the five-minute library check 30 seconds after the minute and allow
  up to 15 seconds for a short coordinator poll to release the journal lock.
  The OMV installer upgrades the original schedule automatically.

### Fixed

- Prevent simultaneous coordinator and library checks from repeatedly
  delaying the first inventory. Preserve active scan progress on overlapping
  checks. Recheck maintenance before admission and leave all safety holds
  and preview approval requirements in place.

## 5.1 - 12.14.2026

### Added

- Automatic scrub cancellation when the fresh check after a successful sync
  finds only ordinary file changes within the configured safety limits.
  The OMV journal records the counts and Pushover explains the cancellation.

### Changed

- Continue already scheduled USB backup or verification, then restore the apps
  after normal health checks. Leave changes for the next scheduled sync.
  Preserve the last successful scrub and weekly or catch-up schedule.

### Fixed

- Keep the coordinator audit open during the pre-scrub check so a failed
  check records its original cause instead of leaving an unexplained running job.
  Exceeded limits, ambiguous results and actual scrub failures still hold maintenance.

## 5.0 - 12.14.2026

### Added

- Optional OMV library inventory, central PostgreSQL provisioning and read-only
  catalog views for other applications. Select live Sonarr and Radarr profiles
  during installation.
- Weekly duplicate and extra cleanup, alternate edition and subtitle protection,
  seven-day quarantine, playback sampling, targeted monitored replacement
  searches, dashboard metrics and Pushover summaries.

### Changed

- The OMV installer schedules an inventory-only preview. Explicit approval
  enables weekly changes after maintenance. Guard keeps its local download
  journal and receives only cached library counts.

### Fixed

- Prevent overlapping multi-episode releases and unknown playback results
  from being treated as safe duplicate removals during library reconciliation.

## 4.13 - 12.10.2026

### Added

- Regression coverage for large move batches and the 100/101 removal boundary.

### Changed

- Report moved files without a count cap and enforce a 100-file removal cap at
  both bundled sync checks. Continue using the configured limits for updated,
  copied, restored and relocated files and the removed-plus-updated percentage
  check.

### Fixed

- Apply the current policy to existing bundled registrations with older move
  or removal limits, without editing the private registration.

## 4.12 - 12.08.2026

### Added

- Regression coverage for 5,000 additions and mixed SnapRAID diffs.

### Changed

- Keep reporting added files while applying absolute limits only to removed,
  updated, moved, copied, restored and relocated files. The removed-plus-updated
  percentage check continues to use the existing protected file count.

### Fixed

- Allow guarded sync to proceed past the file-count checks for large batches of
  new files. Existing bundled installations pick up the policy with the helper
  upgrade and can keep their current registration.

## 4.11 - 12.07.2026

### Added

- Bundle the opt-in Music Manager read broker on OMV. It authenticates local
  Unix peers and grants shared receipts for the existing array guards.

### Changed

- Give guarded maintenance priority over new music reads and allow existing
  readers a bounded interval to drain.

### Fixed

- Recognize the idle broker during OMV upgrades and maintenance recovery while
  retaining the existing checks for active jobs, holds, and busy locks.
- Apply the 60-second resume grace after standalone guarded maintenance,
  including after broker restarts and delayed writer exit.

## 4.10 - 12.07.2026

### Added

- Report detected SnapRAID errors, the automatic fix outcome, and verification
  results in Pushover alerts.
- Show paginated SnapRAID error history below the dashboard drive tiles, with
  counts, verification results and verified repair or operator clearance times.

### Changed

- Cap guarded automatic fixes at five distinct bad positions on one registered
  disk. Larger or unrecoverable incidents stay held for manual intervention.

### Fixed

- Preserve repair details when SMART also requires review, and keep maintenance
  held if the fix is skipped, fails, or leaves errors.

## 4.9 - 12.03.2026

### Added

- Monitor managed USB backup drives once a minute, including when the dashboard
  is closed. Record unexpected awake episodes and any observed raw device holders.
- Return a confirmed idle, unmounted backup drive to standby using the registered
  device and the existing bounded standby verification.

### Changed

- Move Activity overview and Pending work above SnapRAID, consolidate repeated
  observations, and collapse the recovery readiness checks by default.

### Fixed

- Keep USB observation and standby enforcement independent of media-host SSH
  availability, while retaining backup, mount, and device-identity protection.

## 4.8 - 12.03.2026

### Added

- Guarded automatic SnapRAID repair for the verified OMV Extras `12.3-1`
  executable and a confirmed exclusive Sonarr, Radarr and Lidarr writer set.
- Private incident records, recovery metadata copies, and explicit hold
  resolution after a verified recovery.
- SnapRAID Recovery Readiness dashboard with cached observations, scrub coverage,
  configured parity levels, repair evidence, and separate last-successful job dates.

### Changed

- SnapRAID SMART Pushover reports list only disks with issues; complete healthy
  reports use one “All disks passed SMART tests.” summary.
- Maintenance reports distinguish verified writes, a diagnostic reread, and
  unresolved integrity incidents.

### Fixed

- Preserve incomplete SMART diagnostics without reporting an all-disks pass.
- Keep interrupted syncs and reserved or unverified repairs from opening a new
  automatic write after restart, retry, cancellation, or schedule rollover.

## 4.7 - 12.03.2026

### Added

- Confirmed maintenance session cancellation through the OMV CLI and a protected
  dashboard Cancel Maintenance request with explicit worker-stop confirmation.
- Private cancellation history on both hosts and cached cancelled-session results
  that distinguish unfinished work from successful sync, scrub and backup jobs.

### Changed

- Verify worker absence under maintenance, backup, native guarded and array locks;
  require fresh registered mount, source, parity-status and production SMART
  observations before restoring original media application states and policies.
- Latch failed cancellation safety checks for explicit review and retry, without
  repetitive every-minute probes.
- Retain the full startup grace and persist cancellation intent so interrupted
  requests resume cancellation without running any remaining maintenance jobs.
- Preserve scrub catch-up settings and weekly backup obligations; cancelled monthly
  verification retains its immutable baseline for the next eligible Monday.

### Fixed

- Treat unavailable or invalid boot/start observations as unknown, never proof
  that a backup worker exited.
- Prevent same-date scheduling and explicit retry from reopening cancelled work,
  while permitting the next regular daily session at 02:00 Eastern.
- Reuse continuously locked preflight during cancellation SMART checks, avoiding
  nested native lock acquisition while keeping child exclusion descriptors.
- Preserve original application starts and startup grace after lost cancellation
  acknowledgements; never report skipped jobs as successful.

## 4.6 - 12.02.2026

### Added

- Private daily coordinator logs before guarded lock/preflight checks, including
  check results, exact exceptions, mount identities and metadata permissions.
- Configurable log retention (30 days by default), a protected fallback log
  destination, and specific failure reasons in the journal, alerts and dashboard.
- Explicit helper-only repair during failed maintenance holds, requiring idle
  processes and acquired runtime locks while preserving all recovery state.

### Changed

- Keep a recorded failure reason visible through repeated coordinator ticks;
  repeated holds do not rerun preflight or repeat the same error log/alert.
- Document failed-hold upgrades and deliberate operator retry separately from
  normal installation and container deployment.

### Fixed

- Correct held-helper repair compatibility with real existing Guard markers,
  which do not contain a session ID. Validate their published fields against
  the private journal before and under locks, preserving both files unchanged.
- Accept root-owned sticky-bit-protected `/run/lock` for the compatible guarded
  lock inode while retaining strict private directory/file permissions,
  no-follow opens, nonblocking locks and inherited writer exclusion.
- Give failed preflight notifications the actual coordinator log location,
  including fallback logs, before any SnapRAID command has created operation logs.

## 4.5 - 12.01.2026

### Added

- Optional Lidarr maintenance enrollment and authenticated dashboard status, with
  installer detection and private API credential recovery.

### Changed

- Shorten service cards to name/status only and add Lidarr to the responsive grid.
- Move USB SMART beside array drive health, labeled USB, with matching dimensions
  and actual health tints. USB power and mount remain in the backup card.

### Fixed

- Display media-array free space using the same binary units as Drive access,
  avoiding mismatched 3.6 TB versus 3.2 TiB values for the same byte count.

## 4.4 - 12.01.2026

### Added

- Regression coverage for native smartctl power-mode text and default exit codes.

### Changed

- Query live USB power state with `smartctl -n standby -d TYPE DEVICE`, using
  the identity-checked registered USB device and bridge type on OMV.

### Fixed

- Older unsupported JSON-probe cache entries no longer suppress scheduled live
  USB power queries. Ambiguous/error output still cannot establish standby.

## 4.3 - 12.01.2026

### Added

- Dashboard warnings for rejected viewer signals or failed viewer-lease storage.
- Regression coverage for monitoring through a real Host-rewriting Nginx proxy.

### Changed

- Carry visible-tab demand on normal status refreshes; publish its shared lease
  asynchronously while retaining once-per-minute hardware checks.

### Fixed

- Reverse-proxy origin rejection no longer silently stops all three live monitors.
  Archive-action origin and token protections remain enforced.

## 4.2 - 12.01.2026

### Added

- Persistent last-successful caches for media-array free space, USB mount and USB
  power state, retaining their individual observation times across restarts.

### Changed

- Dim old free-space values without adding stale wording. Keep cached USB values
  and show a small top-right exclamation badge when they are old or unconfirmed.
- Show Waiting before a USB monitor has its first known reading.

### Fixed

- Failed or incomplete checks no longer replace known readings or advance their
  success timestamps. Browser-side freshness indicators also age during outages.

## 4.1 - 12.01.2026

### Added

- Media array available space after uptime in the polling card, using the cached
  downloads filesystem check and the format `Media Array: 3.2 TB Free`.
- Estimated extra USB capacity needed for unmatched backup files, including
  allocation rounding, the free-space reserve and temporary copy workspace.
  Count unattempted TV files when movie capacity blocks the TV phase.

- Protected visible-tab heartbeats with bounded, expiring multi-viewer leases for
  USB monitoring; hiding or closing the final tab stops scheduled device queries.

### Changed

- Media-array free-space monitoring now shares the USB monitors' visible-tab
  lease and once-per-calendar-minute schedule. Pause capacity queries with no
  visible viewers and reuse the reading in Drive access.

- Keep download checks and file processing suspended for 60 seconds after
  Sonarr/Radarr restart, with a persisted startup grace that survives coordinator
  interruptions and resets after app restarts or host reboots.

- Run USB power/mount observations once per scheduled minute only while a dashboard
  is visible. Share one check across all viewers and skip reports/device queries
  when idle; existing backup, SMART and maintenance schedules remain independent.
- Compact, equally sized drive tiles show just the drive label and status, with
  USB observation timestamps below the tiles.

### Fixed

- Prevent early Arr access during startup and avoid stopping restored apps again
  when resuming an interrupted restoration. Finish acknowledgements and completion
  notifications wait until the startup grace completes.

- Preserve actual USB observation freshness across unrelated maintenance report
  publications, preventing cached Unknown states from replacing live results.
- Read smartctl 7.3 power-only output as well as modern structured JSON, and
  safely recheck obsolete unsupported-parser caches without waking the drive.
- Removed unused space beneath drive status text on desktop and mobile.

## 4.0 - 12.01.2026

### Added

- Independent once-per-minute, non-waking OMV USB power and mount observations,
  displayed alongside cached SMART in uniformly sized drive tiles.
- Clearly labeled example backup report preview, expanded before results exist;
  examples never replace real observations or write backup history.

- Monthly USB verification on the Monday following the first successful scheduled
  backup of each month, after that Monday's SnapRAID jobs and health checks.
- Private, immutable backup inventories so delayed verification checks the original
  USB backup instead of a library that may have changed over the weekend.
- Dashboard verification schedule/source dates, last verification report and health.

### Changed

- Thursday backups remain unchanged. Failed or missed backups wait for the next
  successful scheduled backup before reserving monthly verification.
- Monday verification has its own supervised verification-only worker and USB
  wake/mount/unmount/standby cycle; it never copies/removes media or consumes a
  weekly backup slot. Preserve active plans and explicit legacy after-backup mode.

### Fixed

- Idle backup publication uses current registration rather than a previous
  session's disabled configuration; status works before the first maintenance run.
- Missing backup telemetry no longer incorrectly claims backup is not configured.

- Avoid treating legitimate library changes after backup as Monday verification
  failures. Optional SHA-256 uses saved Thursday references; default metadata
  verification continues checking file sizes and timestamps.
- Preserve original source dates and inventory identity across restarts, recovery
  and explicit verification retry. Missed Monday sessions are reported without
  automatic late execution; worker uncertainty still retains the maintenance hold.

## 3.9 - 12.01.2026

### Added

- Bounded native SnapRAID configuration reader supporting trusted OMV symlinks
  through root-owned directories, with ownership and write-permission validation.

### Changed

- Use the validated canonical configuration target for native SnapRAID commands;
  refuse alias retargeting during an active guarded workflow.

### Fixed

- Accept OMV's root-owned `/etc/snapraid.conf` symlink to its protected generated
  configuration during installation and runtime, without changing either file.
  Private registration and executable readers continue rejecting symlinks.

## 3.8 - 12.01.2026

### Added

- Repository-owned `snapraid-guarded`, `snapraid-guarded-sync` and
  `snapraid-guarded-scrub` commands, installed together with their shared Python
  engine. Fresh setup registers the initialized SnapRAID layout and mounted UUIDs.
- Private guarded-array registration and archived originals when migrating the
  recognized legacy workflow; preserve existing UUIDs, absolute limits, exclusions,
  percentage guard and scrub settings. Unknown/custom code is left for review.

### Changed

- Use one continuously locked gate/sync transaction, then reuse verified post-job
  status for scrub coverage and notification copy within that invocation.
- Master OMV setup installs the complete workflow instead of requiring external
  operator-maintained scripts. Existing system SnapRAID/tools and an initialized
  array remain prerequisites; setup never starts array work.

### Fixed

- Remove the duplicate pre-sync status/diff pair and redundant post-job status
  reads. A normal combined run uses status, diff, sync, status, diff, scrub, status.
- Retain the fresh pre-scrub diff, final mount/UUID and threshold checks, standalone
  scrub prechecks, explicit failure holds and inherited worker lock protection.

## 3.7 - 12.01.2026

### Added

- USB drive tile showing the latest cached SMART result with green, yellow or red
  health tint and its observation time; missing readings remain neutral Unknown.

### Changed

- Scheduled tasks starts collapsed and expands like Download Removal Rules.
- Rename the host CLI to `media-maintenance`. The master installers migrate
  recognized SSH/sudo, native OMV coordinator and monitor cron references, then
  remove the old executable. Configuration, keys, journals and locks retain their paths.

### Fixed

- Omit unavailable coverage percentages, live progress and ETA from the dashboard
  instead of displaying unavailable placeholders. Available zero values remain visible.
- Refuse unrelated legacy executables, modified cron jobs and ambiguous native
  coordinator jobs during command migration; retain the old helper on incomplete setup.

## 3.6 - 12.01.2026

### Added

- Up to three USB standby requests, waiting ten seconds before each non-waking
  verification; stop on success or uncertain state and revalidate safety on retries.
- Scheduled tasks card below Download Removal Rules, showing Eastern sync/hold
  times, weekly or daily catch-up scrub mode, configured backup/SMART days and
  times, monthly verification, USB power-cycle order and monitoring intervals.
- Prominent cached USB Active/Standby/Unknown status with mount state and record
  timestamp, distinguishing disconnected storage from confirmed standby.

### Changed

- Keep USB asleep during sync/scrub; the existing managed lifecycle wakes and
  mounts immediately before a scheduled backup and finishes monthly verification
  and reports before confirmed worker exit, safe unmount and standby.
- Remove routine USB unmount/standby commentary from final Pushover notifications;
  keep existing failure reporting and private power evidence.

### Fixed

- Distinguish configured schedules, missing/stale observations, disabled backup
  tasks and saved catch-up mode when coverage is unavailable, without claiming
  that a paused host scheduler is enabled or that a cached power state is live.

## 3.5 - 11.30.2026

### Added

- Group Drive access folders on the same observed logical filesystem with one
  capacity display, retaining all per-folder capability checks and visible failures.
- Collapsed warning/error cards with a top-right disclosure arrow, keyboard
  support and expansion state preserved through refresh and pagination.
- Thirty-day recent-download window enforced in both status reads and the browser;
  expired monitoring activity is pruned at startup and during ordinary logging.

### Changed

- Show five recent downloads per page while keeping warning/error groups at ten.
- Use Media Manager and Download Protection & Media Management in the web header;
  rename the policy panel to Download Removal Rules.
- Format pre-sync scan counts on separate lines with capitalized labels, hiding
  equal and zero-valued fields; show No changes recorded when none remain.

### Fixed

- Avoid counting the same filesystem's capacity repeatedly or hiding failed folder
  checks inside a successful grouped entry; unidentified media remain separate.
- Exclude future/expired activity and clamp pagination after the list shrinks,
  without changing rolling metrics, private audit history or torrent cleanup.

## 3.4 - 11.30.2026

### Added

- Executable root-level `install.sh`: selects OMV for filer, omv or openmediavault,
  and media for mediamanager, media-manager or media (case-insensitive).
- Numbered media/OMV selection with guidance and no default for unknown or
  unavailable hostnames; invalid input retries and EOF cancels safely.
- Shell integration tests for every alias, sudo refusal, fallback selection,
  quoted paths/arguments, lookup failures and installer exit-code propagation.

### Changed

- Use `sudo ./install.sh` as the standard installation/upgrade entry point on both
  hosts, media first. Keep explicit `install.py media` / `install.py omv` available.
- Forward installer flags to the existing Python entry point and preserve all
  existing upgrade, locking, deployment and recovery checks.

### Fixed

- Refuse non-root launch with sudo guidance instead of attempting elevation.
- Locate the Python installer relative to the launcher when run from another
  directory, including checkout paths containing spaces.

## 3.3 - 11.30.2026

### Added

- Read-only SnapRAID results card above activity, with independently retained last
  sync/scrub outcomes, recorded durations, scrub coverage and pre-sync scan counts.
- Cached scheduled per-drive SMART health with green/yellow/red tints and explicit
  unknown/incomplete readings; restricted publication works without USB backup.

### Changed

- Move Storage maintenance & media backup below Activity overview and Pending work.
- Remove Deletion & retry details and Record recovery from the web interface.
  Existing automatic retirement, audit evidence and archive API remain compatible.

### Fixed

- Preserve the last scrub result and array health across later sync-only sessions.
- Label scan counts as historical observations and unavailable live percentages,
  scan remaining and ETAs explicitly, rather than estimating unrecorded progress.

## 3.2 - 11.30.2026

### Added

- Isolated installed-helper tests for backup status with missing and enabled
  configuration, existing session preservation, and notification module imports.

### Changed

- Make the running extensionless host helper available as the canonical
  `maintenance` module to its backup sidecars, sharing one coordinator instance.

### Fixed

- Fix `ModuleNotFoundError: No module named 'maintenance'` in installed backup
  status and other backup functions that import shared coordinator utilities.

## 3.1 - 11.30.2026

### Added

- Real OS-level flock regression tests for fresh/repeated setup, competing backup,
  SMART, SnapRAID, watcher and installer locks, exception cleanup, media-host and
  uninstaller compatibility, and checkout-update re-execution.

### Changed

- OMV setup acquires the standalone-compatible backup lock once, creating it when
  absent, in journal/watcher/backup/array order for the full installation context.
- Busy installer/runtime lock errors identify the conflicting path where available.

### Fixed

- Prevent OMV installation and upgrades from conflicting with their own backup
  lock; release all acquired locks when setup fails.
- Report backup locking errors as descriptive setup failures without a traceback.

## 3.0 - 11.29.2026

### Added

- Registered USB power management: automatic wake/mount before use, normal unmount
  and verified standby after reaping, safe failure handling, configurable standby
  methods/inactivity timer, manual commands and explicit compatibility testing.
- Standby-aware daily SMART with explicit bridge type, guarded full measurements,
  retained historical readings and cached unsupported capabilities; dashboard and
  final notifications distinguish power state and unmount/standby outcomes.
- Monthly size/timestamp verification after the first Thursday backup, sharing its
  app hold and USB lifecycle with persisted once-per-month scheduling/results.

- Optional Thursday OMV media backup phase after the session's successful sync,
  optional scrub and production health checks, with persisted slots and plans.
- Native capacity-limited USB mirror with stale cleanup, movie priority, optional
  TV eviction, staged atomic replacement, checksum verification and local audit.
- Required USB SMART, verified SAT overrides, persistent accepted baselines,
  background thermal protection, daily 07:00 Eastern health and bounded progress.
- Coordinated manual run/retry, preview/verification, cancellation, crash recovery,
  registration, non-destructive v1.3 migration, archived legacy cleanup and rollback.
- Read-only navy/cyan backup dashboard with coverage, transfer/capacity metrics,
  thermal history, USB counters and verified application running states.

### Changed

- Rename the app, dashboard, logs, HTTP identity, Docker project/service/image and
  GitHub repository to media-manager. The installer migrates the previous container
  after building, preserving its state, credentials, ports and cleanup overrides.
  Existing storage, configuration and maintenance helper filenames remain compatible.
- Master OMV setup installs missing disk power tools and the selected alternative;
  installation/migration never automatically unmounts or spins down the USB.
- Manual verification uses a supervised managed lifecycle; media remains read-only
  while reports/power observations update. Old frozen sessions retain their plans.

- Add shared writer exclusion between guarded sync/scrub and USB copying,
  retaining the private lock with array history during uninstall.
- Extend both installed host bundles and the restricted maintenance protocol;
  old peers refuse the backup action before any USB write. No new Guard privileges.
- Restore original app states after a terminated USB-only failure only when fresh
  production-array health and source identities pass; preserve the backup failure.
- Keep manual backups independent of the weekly slot; report missed weekly sessions
  without automatic catch-up. Existing active session plans remain unchanged.
- Add operator documentation, installation-specific migration examples and isolated
  regression tests. Existing backups and all journals/registrations are preserved.

### Fixed

- Preserve confirmed backup success across interruption during power cleanup;
  recovery reports the unfinished power lifecycle for explicit review.
- Retain backup/array locks in external command children; a kernel-blocked command
  cannot silently outlive exclusion after a coordinator failure.
- Guard the full daily SMART query against a disk entering standby after its first
  probe; no absent measurement can erase history or advance an accepted baseline.

- Handle absent optional legacy systemd units without treating unavailable status
  as inactivity; archive and retire inactive transient initial-run units safely.
- Replace silent SMART skipping with required-field validation and explicit missing
  measurements; distinguish historical smartctl flags and Seagate packed counters.
- Keep increased-counter incidents latched across restarts until an explicit healthy
  baseline acknowledgement, preserving the previous baseline for review.
- Prevent restoration shortcuts, repeated cron ticks, midnight overruns, lost replies
  and interrupted workers from skipping/repeating the backup or abandoning writers.
- Bound cooling pauses to 60 minutes and transfer stalls to 15 minutes by default,
  excluding intentional thermal pauses and bandwidth throttling from stall detection.

## 2.12 - 11.26.2026

### Added

- Independent OMV array accessibility checks every 60 seconds, including data
  and parity filesystems, missing/offline devices, mount identity, read-only
  filesystems and readable directories. Monitoring continues while sync/scrub
  scheduling is paused or jobs are running.
- Durable high-priority outage/monitoring alerts and normal recovery alerts using
  the existing Pushover keys, with one attempt per incident and bounded batches.
- Master installer setup and maintenance-only removal for the independent
  monitor schedule and private state; existing SMART history remains intact.
- Sync and scrub completion alerts show each job's elapsed execution time using
  the two largest adjacent time units; completed timings survive coordinator restarts.

### Changed

- Omit the SnapRAID scrub-age chart from Pushover status summaries; begin the
  status text at “The oldest block was scrubbed…” when that line is available.
- Remove the redundant date/time header from every Pushover notification,
  preserving the remaining message text, including failure session identifiers.

### Fixed

- Prevent fallback quarantine renames from trusting stale empty directory
  listings on overlay filesystems; reopen the same directory and independently
  reject an existing payload or dangling symlink before rename.
- Isolate disk observations behind a 20-second deadline and independent lock;
  unknown/failed observations retain outages, and stuck workers cannot accumulate.
- Keep notification delivery, status collection and restoration delays out of
  reported job times; retries replace their own timing without losing completed jobs.

## 2.11 - 11.23.2026

### Added

- Read-only pre-sync array/diff gate retaining all existing guarded limits and
  mount/UUID checks, plus a 5% removed/updated-files guard at the final sync boundary.
- Passing diff counts in sync-start alerts; blocked-check alerts replace sync-start
  and retain the reason/counts for explicit operator recovery.
- Post-maintenance SMART reports for physical data/parity disks, private 180-day
  identity-keyed history, counter trends and high-priority critical health alerts.
- Persistent critical/incomplete health review holds; completed sync/scrub jobs
  are preserved when explicitly retrying only SMART diagnostics.

### Changed

- Master OMV setup backs up and syntax-checks a recognized additive shared-script
  adapter while preserving private layout/settings and stronger existing limits.
- Install/upgrade the standalone helper and its array module as a bundle; retain
  SMART history and script backups during maintenance-only uninstall.
- Use the guarded array's confirmed configuration for status, coverage and SMART
  discovery; reject conflicting explicit array configuration before sync.
- Keep raw exception/script output and full drive serials out of notifications;
  use bounded metrics and safe reasons. Pushover remains optional for enforcement.

### Fixed

- Stop announcing sync start before preflight/diff authorization succeeds.
- Distinguish unsupported/unreadable health from failed drives, historical/cable
  warnings from current failures, and unknown SMART fields from numeric zeros.

## 2.10 - 11.23.2026

### Added

- Regression coverage proving failed catch-up scrubs collect fresh status while
  retaining the original failure and maintenance hold.

### Changed

- Discard earlier status snapshots on failure paths before building an alert.

### Fixed

- Prevent failure alerts from reusing a healthy report collected before a scrub
  or restoration failure. Successful progress/completion alerts still reuse
  their current post-job report.

## 2.9 - 11.23.2026

### Added

- Fully automatic scrub catch-up: after successful daily sync, enter daily
  scrubbing above 20% unscrubbed and return to weekly Monday scrubs at 5% or less.
- Optional OMV start/stop threshold settings, durable catch-up state, progress
  reporting and alerts for unavailable coverage or three scrubs without a
  percentage decrease. No manual daily/weekly mode is required.

### Changed

- Use complete, successful, healthy SnapRAID status reports for scheduling;
  partial, timed-out, oversized, unhealthy or ambiguous reports cannot authorize
  an extra scrub or certify catch-up completion. Weekly plans remain intact.
- Preserve the existing guarded scrub command and its operator-configured plan
  and age restrictions; keep Sonarr/Radarr stopped through every planned job.
- Reuse freshly captured status for notifications instead of repeatedly loading
  large content files. Coverage decisions run even when Pushover is disabled.

### Fixed

- Persist decisions and post-scrub observation intent with job phases so crashes,
  restarts and lost finish replies cannot repeat completed jobs or lose mode.
- Keep active sessions from older releases on their original saved job plans.

## 2.8 - 11.23.2026

### Added

- Optional OMV `snapraid_status_timeout_seconds` setting (10–600 seconds) for
  notification status collection, with a 120-second default for larger arrays.
- Preserve bounded partial SnapRAID status output when the deadline expires.

### Changed

- Give read-only SnapRAID status reporting more time to load large content files;
  notification deadlines remain independent of job authorization and recovery.

### Fixed

- Report the actual timeout and limit instead of suggesting a missing executable
  or incorrect configuration when an otherwise working status command is slow.
- Distinguish process launch/permission failures from temporary-output storage
  errors without including private exception details in notifications.

## 2.7 - 11.23.2026

### Added

- Failure alerts include session/date, job phases, original job exit code when
  available, read-only Sonarr/Radarr running-state checks, recovery instructions
  and a bounded SnapRAID status summary.
- Persist job execution counts and structured failure evidence in OMV's existing
  journal; an explicitly authorized retry can produce a fresh failure alert.

### Changed

- Report unknown app state when SSH, agent compatibility or container identity
  prevents verification; never assume an unacknowledged restore left apps stopped.
- Keep notification recovery guidance and the end of SnapRAID's status summary
  within Pushover's message limit. Raw script output remains on OMV.

### Fixed

- Preserve original failed-job exit codes across later interrupted-job checks
  and restarts instead of replacing useful failure context with generic errors.
- Deduplicate repeated failed-job alerts across cron ticks while retaining
  notification-only failure isolation and the existing maintenance hold rules.

## 2.6 - 11.22.2026

### Added

- Optional Pushover application token and user key in Docker environment settings
  and hidden credential entry during media/OMV setup.
- Daily sync start and completion alerts, a Monday sync-complete/scrub-start alert,
  and a final scrub-complete alert after confirmed restoration of Sonarr/Radarr.
- SnapRAID status summaries in completion alerts and optional OMV array
  configuration selection. Maintenance failure alerts identify held job phases.

### Changed

- Keep notification credentials in private configuration and notification attempts
  in the existing OMV session journal to avoid repeated alerts after restarts.
- Use bounded, verified HTTPS delivery and timed read-only status collection;
  unavailable Pushover or status output never authorizes or prevents maintenance.

### Fixed

- Preserve successful job phases and original app running states when notification
  delivery fails or a remote finish acknowledgement must be retried.

## 2.5 - 11.17.2026

### Added

- Safely remove empty orphan child directories after their own 15-minute
  observation period, preserving scope roots and live-torrent directories.
- Show current orphan cleanup holds in retry details without emitting repeated
  warnings. Retire only each completed candidate's verified-empty quarantine.
- Explain the number of warning groups versus repeated events beside pagination,
  including when every group fits on one page.
- Persist orphan-cleanup incident notifications across retries and restarts;
  notify again if the failure changes or recurs after recovery.

### Changed

- Keep routine rejections, successful NFS compatibility fallback and the normal
  deletion settle wait at INFO. Routine orphan scans are DEBUG; successful file
  removal remains activity, without a warning.
- Keep real permission, access, mount-identity and quarantine safety failures
  visible once per unchanged orphan incident while continuing safe retries.

### Fixed

- Stop showing a spinning cursor on unavailable pagination controls; reserve the
  waiting cursor for an active refresh and retain boundary/page-clamping behavior.
- Treat concurrent import/move disappearance as normal only after independently
  verifying saved names are absent on unchanged roots.
- Remove saved-path lists from cleanup warning reasons, simplify stale NFS handle
  details and explain service/import-history failures and mount-identity holds.
- Stop promising that another absence timer will resolve a changed-mount hold.

## 2.4 - 11.15.2026

### Added

- Shared guidance before every installer/uninstaller question, identifying the
  source host/app, command or settings page, expected input and choice effects.

### Changed

- Move the weekly scrub from Sunday at 04:30 to Monday immediately after the
  daily 02:01 Eastern sync succeeds. Keep Sonarr/Radarr stopped through both
  Monday jobs; on every other day restore them after sync. Preserve recorded
  sessions through restarts, failures, midnight overruns and upgrades.
- Explain SSH/sudo authentication sources before the one-time administrator
  session while retaining hidden password/API-key entry and existing prompt defaults.

### Fixed

- Create new OMV scheduled jobs using OMV's native new-object identifier, read
  back its assigned UUID while disabled, and only then migrate direct schedules.
  Recover interrupted creation without duplicate jobs or lost original settings.
- Identify the failed OMV scheduling operation instead of hiding the stage behind
  a generic command error or claiming partially updated settings were unchanged.
- Explain how to obtain the media Docker host's SHA256 fingerprint from a trusted
  session and paste only its SHA256 token into OMV's waiting verification prompt.
- Tell legacy setup users where to get the OMV public key and to copy its single
  key line without Markdown code-block markers.

## 2.3 - 11.15.2026

### Added

- One root installer with media and OMV modes for initial installation and
  future upgrades, including one-time interactive SSH key enrollment and
  automatic OMV coordinator scheduling.
- Recovery of an existing Guard container's settings, state bind, runtime IDs,
  status port and standard cleanup overrides when using a new checkout.

### Changed

- Replace the long installation guide with a short media-first, two-server
  process; retain the detailed manual reference in INSTALL_SUPPLEMENT.md.
- Update recognized installed maintenance helpers while preserving credentials,
  dedicated keys, journals and unrelated SSH connections. Record original
  guarded-script jobs before disabling their direct schedules through OMV.

### Fixed

- Remember cleanup Compose overrides for subsequent upgrades, preserve existing
  state mounts, and refuse upgrades during active maintenance or unsafe conflicts.
- Migrate known manual-install service-home restrictions and non-PAM account
  locks without modifying administrator accounts or SSH service configuration.

## 2.2 - 11.13.2026

### Added

- Paginated warning/error cards with ten groups per page, all four navigation
  controls, repeat counts, filenames, reasons, recovery IDs and next steps.
  Retain up to 1,000 events per severity and show the latest 100 groups of each
  warnings/errors in the last 24 hours; preserve independent rolling counters.
- Quarantine mismatch diagnostics identify which saved file attributes changed,
  retaining the same identity checks and manual-recovery safety hold.
- Host uninstallers remove current and manually installed v2.1 maintenance setup,
  with preview, active-job/hold protection, and fresh reinstall support.

- Separate OMV and media Docker-host installers for maintenance setup steps 1–3.
  Create missing helper/config/key/account files, verify existing restrictions,
  pin a console-verified host key, and perform a read-only remote connection test.
- Repeat-run tests verify existing contents, permissions and modification times
  remain unchanged; partial installations resume without regenerating keys.

### Changed

- Shorten warning-card filesystem paths to filenames and reuse the approved
  palette for category, file, reason, recovery and retry information.
- Log normal delete requests, local cleanup attempts and dry-run previews at
  INFO instead of WARNING; retain genuine blocked cleanup and rejection warnings.

- Document the OMV → Docker → OMV verification sequence and preserve a separate
  manual setup reference. Scheduling remains an explicit OMV step.
- Isolate maintenance SSH from normal client config, default identities, SSH
  agents, global host pins and multiplexed administrator connections.

### Fixed

- Refuse incompatible existing helpers, keys, accounts, permissions or settings
  instead of overwriting or repairing them. Never edit/restart SSH or modify
  ordinary administrator access during installation.

## 2.1 - 11.08.2026

### Added

- Two-server OMV/SnapRAID maintenance coordinator: stop Sonarr/Radarr at 02:00
  Eastern, run daily 02:01 sync and Sunday 04:30 scrub, and restore apps after
  all jobs succeed. Hold apps between Sunday jobs and through overruns.
- Durable job/container recovery state, serialized execution, original restart
  policy preservation, explicit failed-job retry, and dashboard maintenance status.
- Restricted SSH agent on the Docker host; OMV requires session-matched stop
  and NFS-write-flush acknowledgements before executing its local SnapRAID jobs.
  Hostname, dedicated key and verified host keys are configured at installation.

### Changed

- Suspend Guard torrent processing and expected Arr diagnostics during host
  maintenance. qBittorrent can keep downloading to storage outside SnapRAID.

### Fixed

- Prevent maintenance-controlled apps from automatically restarting with the
  Docker daemon while SnapRAID work is pending. Failed/interrupted jobs retain
  the maintenance hold instead of resuming imports at a fixed deadline.
- Retry lost finish acknowledgements without re-running successful SnapRAID
  jobs or stopping apps that the Docker host has already restored.

## 2.0 - 11.05.2026

### Added

- Recent downloads pagination with First, Backward, Forward and Last controls;
  show ten decisions per page from up to 100 retained entries.
- Explicit `STATUS_PUBLIC_ORIGIN` for authenticated TLS/Host-rewriting proxies,
  preserving source-IP and action-token checks with actionable error messages.
- Persistent per-record retirement-check explanations and full scoped
  read/write/fsync/readback/delete probes for all four cleanup directories.

### Changed

- Limit displayed warnings/errors to the last 24 hours, excluding future-dated
  events. Preserve the independent rolling statistics and existing audit history.
- Verify probe deletion independently, retain replacements, and show missing
  writable aliases or permission failures with Compose recreation guidance.
- Finish confirmed-absent, already-requested deletions without waiting old
  retry backoff, preserving deletion audits without permitting local cleanup.

### Fixed

- Prevent an archived record from being recreated by the same poll's stale
  qBittorrent inventory. Preserve future processing of real reappearances.
- Separate archive origin failures from token expiry; rejected requests no
  longer suggest they may have been queued. Normalize valid origin host case
  and default ports without trusting forwarded headers or allowing CORS.
- Explain why filesystem holds cannot retire instead of silently hiding missing
  evidence, remaining paths, inaccessible mounts or changed mappings.

## 1.9 - 11.05.2026

### Added

- Automatic orphan cleanup in the four dedicated completed/incomplete TV/movie
  download directories after 15 continuously observed minutes without ownership
  by any qBittorrent torrent. Includes sidecars and old untracked partials.
- Persistent orphan candidates, deletion audits and interrupted-quarantine
  recovery; separate opt-in Compose override grants only four writable scopes.
- Expandable dashboard Removal rules reference covering all percentage bands,
  deadlines, protection exceptions, import cleanup and optional orphan removal,
  generated from runtime policy constants without initiating checks or actions.

### Changed

- Orphan deletion is independently authorized by sustained client absence, even
  without import history. Files remain reserved while owned by any client
  torrent; API/access uncertainty resets orphan eligibility.
- Treat seeding as completed, with confirmed all-video Arr import and ordinary
  import grace before removal with data; no extra seed-time/ratio retention.
- Apply zero-total-seeder waits by current percentage: below 15% waits 3 hours,
  15% to under 50% waits 3 days, and 50% to under 80% waits 7 days. Preserve
  continuous seeder-absence history across band changes and peer progress.
- Add an absolute exact, case-insensitive `save` tag exemption for every Guard
  stop, rejection/replacement and torrent/file deletion, including completed
  imports and bad releases. Refresh tags at action boundaries and pending retries.
  Protection ends on tag or manual client removal; no permanent orphan ignore.
- Positive total swarm seeders protect shorter incomplete-download timeouts.
  Below 80%, require thirty observed days with zero active connected seeders
  before replacement/deletion, resetting the observation when a seeder connects.
  Torrent added date is no longer a removal deadline. Preserve 80% timeout
  retention, percentage-band seedless waits and intentional pause/queue exclusions.
- Keep metadata's ten-minute zero-payload failure unless save/positive totals
  protects it. Positive-total metadata can use the thirty-day zero-active rule
  with explicit zero-target timeout proof and restart-safe Guard-stop recovery.
- Only save exempts completed-import cleanup and dangerous/no-media rejection.
  Every Guard-rejected incomplete torrent requests Arr replacement first.
- Policy 4 resets legacy timeout observations while preserving journal/audit/file
  evidence and valid Guard-stop provenance; no database or environment reset.
- Show orphan removals in recent activity without inflating torrent cleanup
  counts. Show orphan cleanup configuration separately on the status page and refresh
  queued Forget record results every two seconds. Keep record archival separate
  from filesystem cleanup; preserve journals and historical audits on upgrade.

### Fixed

- Resolve incomplete-directory and unknown legacy leftovers automatically when
  the orphan override is enabled, using saved identities and guarded quarantine.
- Bring Forget record failures into view and preserve proxy Host ports in the
  installation example so same-origin archival works on nonstandard ports.

## 1.8 - 11.04.2026

### Added

- Automatic archival of stale records after a fresh qBittorrent inventory and
  independent absence verification of every saved completed, incomplete and
  quarantine path. Captured filesystem observations support orphaned holds.
- Per-record **Forget record** confirmation on the status page. Requests persist
  across restarts, are handled by the polling thread, and archive bookkeeping
  without deleting files or claiming successful cleanup.
- Audit archives retain original pending/evidence/retry/timer rows. Recovery
  results and recent archives are visible separately from historical warnings.

### Changed

- Permit verified retirement and explicit archive-only requests in dry-run mode;
  torrent stops, Arr blocklisting and all payload deletion remain disabled.
- Protect the archive endpoint with proxy-IP checks, same-origin validation,
  an action token, bounded JSON/queue limits and stale-record revision checks.
- Read active bookkeeping directly for current web counters after retirement,
  while connection and drive probes remain cached and independent of requests.

### Fixed

- Retire orphaned holds when their saved locations are verifiably empty instead
  of retaining them indefinitely. Unreadable or changed mounts and unavailable
  client inventories remain inconclusive; unknown legacy paths require explicit
  archive-only review.

## 1.7 - 11.03.2026

### Added

- Single-page web status dashboard inside the existing container: service and
  drive health, recent download decisions, pending deletion phases, retry holds,
  import waits, 6/12/24-hour statistics, warnings and errors.
- Approved navy/slate and cyan design with responsive layouts, auto-refresh,
  explicit stale/unavailable states and expandable download details.
- Restricted GET/HEAD routes, actual-peer IP/CIDR allowlist, concurrency limits,
  no-store responses and browser security headers behind your authenticated Nginx.

### Changed

- Replace the v1.6 `--status` CLI with the web page. Preserve existing monitoring
  history and add a bounded recent-decision table without changing deletion data.
- Run diagnostics on a bounded background schedule, separate from torrent polling
  and HTTP requests. Keep temporary write tests inside state and the verified
  completed cleanup alias. Nginx provides authentication/TLS on its existing host.
- Add configurable status port, private host binding and allowed proxy clients;
  document Docker firewall restrictions and upgrade/reverse-proxy setup.

### Fixed

- Keep slow probes and browser traffic independent of polling; stale observations
  and lost browser connections no longer appear as current service health.
- Render download/log strings as text, redact configured credentials and retain
  fail-closed cleanup, dry-run and independent heartbeat behavior.

## 1.6 - 11.02.2026

### Added

- Host-invoked `--status` command with colored, terminal-width-aware output:
  live qBittorrent/Sonarr/Radarr authentication, polling heartbeat, managed
  torrent states, drive readability/free space and temporary-file write tests.
- Persistent rolling 6/12/24-hour cleanup, rejection-candidate, warning and error
  counts, recent issues, daemon start time and last completed-poll counters.

### Changed

- Store monitoring history separately beside the configured journal, retaining
  seven days of events and twenty recent issues per severity across log rotation
  and restarts. Collection starts on upgrade; partial windows are labeled.
- Document the Docker-host command, exit codes, write-probe boundaries and
  upgrade procedure. Existing cleanup authorization and journal data are preserved.

### Fixed

- Keep independent status results visible when a dependency fails; missing
  databases are reported without creating or migrating them during diagnostics.
- Escape terminal controls and redact configured credentials in status details;
  reject mismatched cleanup aliases and symlinked drive paths before write tests.

## 1.5 - 10.27.2026

### Added

- Persistent timeout rules for downloads stalled with zero downloaded bytes for
  one hour, or stalled below 25% complete with zero reported swarm seeders and
  no progress for seven days. Timers survive restarts and reset on recovery.
- Arr-first failed-download blocklisting and replacement requests for stalled
  downloads, followed by explicit qBittorrent deletion with tracked files.
- Boundary, restart, tag-scope, recovery-race and real-file verification tests.

### Changed

- Shorten the observed metadata timeout from one hour to more than ten minutes.
- Require an explicit `movies` or `tv` tag for all three timeout rules, alongside
  existing unambiguous Arr ownership. Paused, stopped and queued downloads do
  not start timers; other existing screening/import rules keep their scope.
- Add `stalled_wait` automatically while preserving existing state and metadata
  timers. Existing eligible metadata waits may time out on the first v1.5 poll.

### Fixed

- Retain downloads when stall evidence recovers, swarm seed counts are unknown,
  tags change, API calls fail or filesystem checks are inconclusive.
- Keep stalled leftovers pending until independent absence verification; a past
  stall never authorizes local unlink or writable incomplete/library mounts.

## 1.4 - 10.23.2026

### Added

- Fifteen-minute boundary coverage for Sonarr/Radarr pending deletion phases
  and real-file leftover removal using refreshed import history.

### Changed

- Default successful-import retention to 15 minutes after every selected video
  has confirmed Arr import history. Existing explicit environment values remain
  effective; set `IMPORT_GRACE_MINUTES=15` and recreate to adopt this interval.
- Keep bad-release blocklisting/removal separate from successful-import cleanup.

### Fixed

- Align example configuration and operator instructions with the requested
  15-minute post-import delay. No journal migration is required.
- Clean eligible completed files even when the same record contains incomplete
  leftovers. Keep restricted leftovers pending with actionable manual recovery
  instead of repeatedly attempting forbidden local removal.
- Verify restart recovery from an older NFS EINVAL failure and saved quarantine
  using the existing v1.3 compatibility fallback and persisted retry holds.

## 1.3 - 10.23.2026

### Added

- Eastern Time log headers and deadlines with automatic EST/EDT changes and
  explicit UTC offsets, including SSH event viewer support.
- Guarded NFS-compatible quarantine rename when the filesystem rejects the
  no-replace rename flag. Require an empty, runtime-user-owned private directory;
  retain file identity, import/rejection authorization and post-move checks.
- Eastern `retry_at` in filesystem deferrals, including a later cleanup backoff
  deadline when one is active.

### Changed

- Install OS timezone data and set the container timezone to America/New_York.
  Internal epoch timestamps, UTC API parsing and elapsed intervals are unchanged.
- Keep atomic no-replace rename where supported. Only unsupported-operation
  errors allow the private-directory fallback; permission and I/O errors retain
  files. No new settings or database migration; existing journals resume.
- NFS fallback requires that no other process with the same UID or root modifies
  Guard's private quarantine while cleanup runs.

### Fixed

- Allow authorized leftover cleanup on NFS implementations returning EINVAL for
  RENAME_NOREPLACE instead of indefinitely repeating Invalid argument errors.
- Avoid duplicated errno text when reporting the exact failed cleanup target.

## 1.2 - 10.22.2026

### Added

- Compose `GUARD_UID` and `GUARD_GID` settings to match host download ownership.
- State ownership migration and parent-directory permission troubleshooting.

### Changed

- Run the image and Compose service as UID/GID 1000:1000 by default instead of
  65534:65534. Custom non-root IDs are supported through Compose `user:`.
- Existing installations must stop Guard, back up state, update state ownership,
  then rebuild/recreate with the existing cleanup override. No schema migration.

### Fixed

- Default local cleanup identity now matches downloads owned by UID/GID 1000,
  allowing access where parent-directory permissions grant that owner deletion.
  Read-only mounts, cleanup authorization, and library protections are preserved.

## 1.1 - 10.22.2026

### Added

- Numeric INFO status every 60 seconds after completed polls: pending deletion,
  deletion verification, waiting for import, import grace, metadata waits,
  filesystem holds and cleanup retries.

### Changed

- Move polling heartbeat messages to DEBUG; Docker healthcheck markers remain
  tied to completed polls.
- Refresh bad-release evidence before pending destructive actions and immediately
  before API deletion. Local rejected leftovers require verified rejection evidence.
- Preserve existing rejection rules and verified zero-payload metadata timeouts;
  a timeout never authorizes deleting files. No new settings or schema migration.

### Fixed

- Retain recovered or inconclusive payloads when an old rejection is retried.
- Recheck import history for the exact current file list before API deletion,
  and defer deletion if ownership categories or tags changed during processing.

## 1.0 - 10.21.2026

### Added

- One-hour observed metadata-download timeout for Sonarr/Radarr torrents, with
  persistent timers, Arr blocklisting before removal, and zero-payload audit evidence.
- Read-only SSH log viewer with event blocks, indented details, terminal-width
  wrapping, rotation following and optional container execution.
- Recognize zero-data `queuedDL`, `metaDL` and `forcedMetaDL` downloads using
  explicit zero progress, lifetime downloaded bytes and completed bytes.

### Changed

- Start the metadata timer when Guard first observes metadata downloading;
  preserve it across restarts and reset it on observed state exit, disappearance,
  torrent replacement or ownership change. Queued downloads do not time out.
- Use bright dark-background ANSI colors, replacing blue activity with cyan.
- Wait normally for zero-data queues and metadata downloads with empty file
  metadata; their download directories do not need to exist yet.
- Upgrade adds the SQLite `metadata_wait` table without replacing existing
  journals or file evidence. No new environment settings are required. Rebuild
  and recreate the image, retaining any cleanup override and existing `/state`.

### Fixed

- Zero-data queued and metadata torrents no longer block unrelated leftover
  cleanup. Known files/content paths, unresolved filesystem holds, prior data,
  missing counters and API failures retain normal ownership protections.
- Reject timed-out zero-payload magnets without inventing filenames or claiming
  filesystem deletion. Missing Arr queue matches and unconfirmed blocklisting
  still prevent removal; recovered metadata or changed data retain the torrent.
- Make long audit messages readable over SSH without discarding details or
  embedding color codes in saved logs.

## 0.9 - 10.21.2026

### Added

- Persistent automatic cleanup retries at 60, 120, 240, 480, then 900 seconds,
  with the next retry time and attempt count in diagnostics.

### Changed

- Download logs use names and recorded paths instead of infohash identifiers,
  including after restart or removal from qBittorrent.
- Share failed ownership checks within a poll to avoid repeatedly querying the
  same missing metadata for every leftover. Successful checks remain fresh.

### Fixed

- Identify the specific live torrent blocking leftover cleanup when its file
  metadata is unavailable, alongside the affected leftover's saved paths.
- Prevent cleanup API and safety-check failures from retrying every poll;
  restart preserves deadlines and successful verification clears retry state.
- Omit query strings from HTTP error endpoints and include the exact target
  path when a local removal fails.

## 0.8 - 10.21.2026

### Added

- Startup log reports whether automatic leftover cleanup is enabled, its settle
  interval, and its writable completed-root alias.

### Changed

- Pending disk verification distinguishes disabled cleanup, the deletion settle
  deadline, and paths still present after an automatic cleanup attempt.

### Fixed

- Replace the ambiguous “waiting for settle/cleanup or manual review” warning
  with the actual blocker and instructions to enable the cleanup override.
- Correct host/container path examples to `/mnt/downloads/complete` and
  `/downloads/complete`; clarify the separate `/cleanup/completed` write alias.

## 0.7 - 10.20.2026

### Added

- Persistent filesystem-error holds and per-torrent retry backoff of 30, 60,
  120, 240, then 300 seconds, including across daemon restarts.
- Regression tests for stale handles during resolution/stat/open, ffprobe I/O
  failures, incomplete-torrent retention, recovery, and dry-run journal safety.

### Changed

- Check actual stat/open/read access and preflight tracked files before destructive
  operations. Completion-state changes cannot bypass unresolved filesystem errors.
- Add a filesystem_retry SQLite table automatically without discarding existing
  state. No new environment settings are required.

### Fixed

- Treat ESTALE and unresolved filesystem access failures as DEFER validation,
  never as proof of invalid media.
- Recheck access after failed ffprobe validation; defer reported I/O errors and
  malformed probe responses while still rejecting readable, genuinely invalid media.

## 0.6 - 10.20.2026

### Added

- Persistent per-file deletion manifests and independent checks for every saved
  download name before reporting cleanup complete, with an audit of verified work.
- Opt-in automatic removal of unchanged completed-download leftovers using a
  dedicated writable bind, current import/ownership checks and private quarantine.
  Verified payloads are permanently unlinked immediately after the final identity
  check; they are not sent to a recycle bin.
- Filesystem tests for replacement races, restarts, mounts, permissions,
  unselected files and protection of imported library copies/hardlinks.

### Changed

- Keep cleanup pending when files remain or verification is uncertain. Allow
  qBittorrent 120 seconds by default before optional local fallback.
- Add evidence/audit SQLite tables without discarding existing records. Legacy
  missing-torrent records without manifests require manual review. Existing
  orphans from already-cleared v0.5 records are not adopted automatically.
- Deployment: standard downloads remain read-only. Enabling completed-download
  fallback requires compose.cleanup.yaml and CLEANUP_COMPLETE_HOST_PATH matching
  QBIT_COMPLETE_DIR. No writable library or download-parent mount is permitted.

### Fixed

- Do not treat torrent disappearance alone as proof that the files were deleted.

## 0.5 - 10.20.2026

### Added

- INFO-level import-wait reasons that distinguish missing import evidence,
  filename mismatches, partial imports, history lookback, and confirmed imports
  still within the cleanup grace period. Log reasons when they change.
- Recurring `CHECK import` summaries show completed candidates and matching
  history hashes, retaining the default 60-second check interval.

### Changed

- Recognize successful import evidence immediately, while retaining the
  configured post-import grace period before deleting tracked downloads.
- Completed-video acceptance now says history is being checked rather than
  suggesting import is missing before the history check runs.
- Upgrade: preserve `.env` and `/state`, rebuild and recreate the container,
  and review `CHECK import`/`WAIT import` in dry-run mode before enabling deletion.
  No new settings or database migration are required.

### Fixed

- Recognize numeric `downloadFolderImported` history event `3` from Radarr and
  Sonarr. Numeric `5` is no longer accepted as import evidence; it represents
  episode deletion in Sonarr.

## 0.4 - 10.20.2026

### Added

- Classic color-coded live Docker logs, approved light/dark palette samples,
  and `LOG_COLOR=always|auto|never`. Persistent audit logs remain plain text.
- Docker healthcheck based on a completed-poll heartbeat, configurable with
  `HEALTHCHECK_MAX_AGE_SECONDS` (default 300), plus periodic processing status logs.
- Cleanup safety regression tests covering restarts, retries, changed media,
  partial imports, missing Arr queue entries, dry runs, and unconfirmed blocklisting.
- Release metadata validation and extraction of the current version's changelog
  entry for GitHub Releases.

### Changed

- Use two-part version numbers beginning with `0.4`; preserve historical versions.
- Revalidate completion, current selected media, import history, and the import
  grace interval before every imported-download deletion attempt, including retries.
- Keep imported cleanup separate from rejection processing, including older
  journal entries in rejection phases. Successful imports never call Arr blocklisting.
- Replace `RELEASE_NOTES.md` with this changelog; releases use only their matching
  version entry and are explicitly marked Latest. Manual release dispatch must run from `main`.
- Move detailed setup, upgrades, configuration, and troubleshooting into `INSTALL.md`.
- Upgrade: keep the existing `.env` and `/state` journal; no schema migration or
  new required configuration is needed. Rebuild and recreate the container with
  `DRY_RUN=true`, review decisions on the media server, then enable cleanup.

### Fixed

- Preserve rejected downloads when Arr returns HTTP 404 without confirmed blocklisting.
- Preserve downloads during upload-side rechecks, absent completion metadata,
  unfinished selected videos, and symlink escapes from the completed directory.
- Reject truncated or malformed Arr history pagination instead of treating it as
  complete import evidence.
- Correct outdated agent guidance and state-directory setup/upgrade instructions.

## 0.3.1 - 10.20.2026

### Added

- Regression tests for qBittorrent login responses and protected-session validation.

### Changed

- Support qBittorrent 5.2+ HTTP 204 empty login responses alongside legacy HTTP
  200 `Ok.` responses, preserving SID and `QBT_SID_<port>` cookie authentication.
- Store the SQLite journal and rotating logs in the host bind mount
  `/config/torrent-guard:/state`. Existing named-volume data must be copied
  explicitly when changing mounts; it is not transferred automatically.

### Fixed

- Resolve repeated `qBittorrent refused login: ''` failures on newer qBittorrent.
- Verify `/api/v2/app/version` after login; reject invalid credentials, arbitrary
  empty HTTP 200 responses, malformed responses, and failed session verification.
- Upgrade: keep existing credentials and settings; rebuild and recreate the
  container. Ensure UID/GID 65534 can write the state directory.

## 0.3 - 10.20.2026

### Added

- Separate final `/downloads/complete` and temporary `/downloads/incomplete`
  directory support through `QBIT_COMPLETE_DIR` and `QBIT_INCOMPLETE_DIR`.
- Regression tests for incomplete suffixes, path mapping, late file availability,
  and incomplete-to-complete moves.

### Changed

- Normalize an optional trailing `.!qB` suffix for metadata classification:
  `.exe.!qB` remains dangerous and `.mkv.!qB` remains a video filename.
- Wait for final renamed, readable files under the configured completed directory
  before ffprobe checks; missing or moving files defer inspection.
- Upgrade: mount the host parent containing both directories, confirm qBittorrent
  path settings, leave “Append .!qB extension to incomplete files” enabled,
  rebuild, and review a dry run. Existing SQLite state remains compatible;
  never erase `/state` or run `docker compose down -v` during upgrades.

### Fixed

- Avoid false rejection of transiently absent media during final moves.

## 0.2 - 10.20.2026

### Added

- Completed-torrent inspection regardless of initial age, with category or
  optional `tv`/`movies` tag ownership and conflict protection.
- ffprobe checks for readable video streams in every selected video using a
  read-only download mount. Invalid media follows rejection/blocklist cleanup.
- Import-history cleanup for the same infohash only after every selected video
  is imported after torrent creation and the import is at least 10 minutes old.
- Rotating persistent audit logs alongside Docker logs, plus expanded offline tests.

### Changed

- Migrate v0.1 SQLite journals in place to support restart-safe imported cleanup.
- Require `DOWNLOADS_HOST_PATH` in Compose, with corresponding
  `QBIT_DOWNLOAD_ROOT` mapping and read permissions for UID 65534.
- Upgrade: merge new settings into the existing `.env`, verify categories and
  tags, rebuild, review dry-run logs, then enable cleanup. Retain existing state.

### Fixed

- Preserve media on inaccessible mounts, missing history, partial multi-video
  imports, and Arr API errors. Keep bad releases stopped when no queue match exists.

## 0.1 - 10.20.2026

### Added

- Initial Docker Compose daemon using qBittorrent and Sonarr/Radarr APIs.
- Early selected-file extension screening, optional no-video rejection, configured
  category scope, and recent-download filtering.
- Stop suspicious torrents, request Arr blocklisting, explicitly delete tracked
  data with qBittorrent `deleteFiles=true`, and verify torrent disappearance.
- Persistent SQLite retry journal, dry-run default, non-root container, automated
  unit tests, and operator documentation; no Docker socket required.

### Changed

- None; initial release.

### Fixed

- None; initial release.

Across all versions, ffprobe is a stream-metadata check, not full decoding,
checksum verification, or malware certification. qBittorrent deletes its tracked
download data; torrent disappearance does not prove removal of orphaned files.
Imported library copies and hardlinks must remain intact. Cleanup can interrupt
seeding; operators must account for tracker requirements.
