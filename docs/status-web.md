# Web status maintenance

Read `AGENTS.md` first. This focused workflow covers `status_report.py`,
`status_web.py`, `web/`, Docker packaging and `tests/test_status.py`. Operator
setup is in [INSTALL.md](../INSTALL_SUPPLEMENT.md#web-status-page).

## Isolation and data

- Read `maintenance.json` beside STATE_DB for current host-maintenance status.
  The HTTP path only reads this bounded marker; it never controls Docker or jobs.
  Suppress expected Arr checks while active, show the host detail using safe
  text rendering and reuse the approved palette. Missing means not installed;
  malformed/unreadable existing markers keep Guard processing suspended.

- Keep Guard polling and its SQLite logging handler on the main thread. HTTP
  reads combine cached diagnostics, current read-only bookkeeping and heartbeat.
  The archive POST route may insert a bounded archive request through its own SQLite
  connection. Status requests may record a short-lived viewer demand hint in memory; a background publisher persists its aggregate lease. HTTP threads never edit active work, poll APIs, delete files, log
  through the main SQLite handler or run probes. See [retirement](record-retirement.md).
- `StatusCache` runs diagnostics in a subprocess with a 120-second limit and
  waits sixty seconds after completion. Each drive probe has a ten-second limit.
  Preserve old results after collection failures; show their age and mark them
  stale after 180 seconds. Never let monitoring refresh the polling heartbeat.
- Open existing journal/history with SQLite `mode=ro`, `query_only` and bounded
  busy waits, never `immutable`. Do not construct Guard/PendingStore from a
  diagnostic. Cache failures per section without hiding other results.
- Only qBittorrent authentication uses POST. Other checks use GET; never invoke
  stop, blocklist, deletion, ffprobe or full Arr history scans from monitoring.
- Keep history at `<STATE_DB>.status.sqlite3`. The additive `activity` table
  retains up to 100 emitted decisions within 30 days, not a synthetic torrent processing ledger.
  Preserve v1.6 tables/events and handle an older history lacking this table.
  Retain seven days of metric events and 1,000 issue events per severity. Counts are
  exact rolling emitted-event totals, overlap and include dry-run candidates;
  they are not unique downloads, imported episodes or reclaimed disk space.
- Label partial history and recording failures; do not backfill guesses from
  rotated logs. Show import snapshot timestamps, journal phases and retry
  deadlines. Persisted counters exclude dry-run-only observations.

## Filesystem boundaries

- Map locations relative to the trusted qBittorrent root. Open every filesystem
  component without symlink following. Read checks only list/check space.
- Never write-test the parent download mapping or libraries. State is writable
  by design. Test all four complete/incomplete TV/movie writable cleanup aliases
  after device/inode matching to their mapped read-only folders; missing mounts
  and write/delete failures must be visible. Keep the legacy completed alias
  check when that fallback is enabled.
- Use random exclusive mode-0600 test files, descriptor-relative write/fsync/
  readback/remove and identity checks before removal. Never unlink replacements.
  As with cleanup, same-UID/root processes must not race directory/probe changes.
  Timeouts may leave only the probe's own file; never sweep to recover it.

## HTTP and browser boundaries

- Serve only packaged `/`, `/app.css`, `/app.js`, `/icon.svg` and `/api/status`
  through GET/HEAD routes. POST `/api/forget` queues archive-only bookkeeping;
  it must validate the actual peer, the exact configured STATUS_PUBLIC_ORIGIN
  (or Origin/Host when unset), per-process action token,
  JSON content type, 1-KiB body limit and record revision. No CORS grants,
  destructive actions, arbitrary files, URL credentials or third-party assets.
  Legacy POST `/api/usb-viewing` uses the same source/origin/token/body gates and only
  records visible-tab demand; it cannot trigger a synchronous hardware request.
- Nginx owns authentication/TLS for the entire hostname. The app checks actual
  connecting IPs/CIDRs, never proxy-provided identity or X-Forwarded-For. Defaults
  publish host loopback and allow only loopback; remote proxies require explicit
  private binding/allowlist and Docker-aware firewall configuration. Reject `/0`.
- Bound concurrency to eight handlers, the accept queue and connection timeouts.
  Suppress client-controlled request logs and transport tracebacks. Keep all
  responses no-store, nosniff, frame-denied and under a self-only CSP.
- Redact configured credentials before persistence/display. Browser rendering
  must use textContent and DOM creation, never innerHTML for remote text. Keep
  stale, unavailable, unconfigured and zero states distinct. HTTP freshness is
  separate from daemon liveness. Refresh only reads cached diagnostics/current bookkeeping.
- Do not redact opaque record IDs/revisions into unusable protocol values;
  redact human names, reasons and messages. Keep request results and archives
  distinct from deletion success. Current active counters may be read directly
  from SQLite; diagnostics must still not run on HTTP requests.

## Design and validation

See [design validation](status-design.md) for the concept/browser comparison.
Use [status-palette.svg](status-palette.svg) and the layout reference
[status-concept.png](status-concept.png). The concept contains example data;
never ship those values as live defaults. Tokens: background `#0b1220`, surface
`#121d2e`, border `#26364a`, text `#e8eff7`, secondary `#a7b7ca`, accent `#50d8ed`,
healthy `#63d69a`, waiting `#f6c76b`, error `#fb8792`, dry-run `#d1a5f5`.

Use plain HTML/CSS/JavaScript, uniform gutters, system fonts, readable tables
and responsive stacking. Keep all dates Eastern with an explicit offset in full
timestamps. Missing metrics are dashes, not invented zeros. No browser action
may change torrent state.

Run the root checks plus real HTTP tests, no-probe-on-request checks, proxy
spoofing/path/action rejection, additive history and real temporary-file tests.
Check browser console, CSP, desktop/mobile overflow, range buttons, refresh,
expandable details, initial/unavailable/stale states and malicious text as text.
Use disposable API fixtures for Docker/browser tests; never contact production
or claim these tests validate its API/import/mount configuration.

## v1.9 recovery feedback

Show the configured orphan policy separately from completed evidence fallback.
Archive requests refresh status every two seconds while queued and display errors
in view after closing the dialog. Forget record remains archive-only; it never
triggers the independent orphan policy. Preserve Host including its port at the
proxy; retain the strict Origin/Host and action-token checks.

Include `ORPHAN removed` in recent activity without counting individual orphan
items as imported-torrent cleanup metrics. In v2.5 this activity can also
describe an empty directory; keep the label "Orphan removed" neutral.

## Removal policy reference

The expandable Removal rules panel displays a pure `removal_reference()` payload
from `guard.py`, generated from the same percentage/duration constants that govern
runtime checks. List the absolute live save-tag exemption and positive-total-seeder protection
first. Include all zero-total-seeder bands, 80% incomplete retention,
30-day zero-active-seeder observation, inactive stalls, metadata waits, dangerous/no-media
rejection, completed/seeding imports and optional orphan cleanup. Clearly state
pause/queue, tag/ownership and 80% exceptions, replacement-first ordering and dry
run. No HTTP request may evaluate torrents, probe drives, or mutate cleanup state
to generate this reference. It remains available before diagnostics finish.
Use the approved palette/spacing, semantic table headers and keyboard-operable
details disclosure. Verify desktop/mobile wrapping, opening/closing the panel,
refresh preserving its state, policy values and safe text rendering in Chromium.

The thirty-day rule is based on observed zero active connected seeders, resetting
on a connection; never label it as torrent age. Save overrides completed/imported
and dangerous/no-media cleanup too. Positive totals only protect incomplete
shorter timeouts. Explain that save protection ends when the tag/client is removed,
so it does not create a permanent orphan ignore. Keep these facts from the pure
runtime reference, using the existing palette and wrapping on desktop/mobile.

## Archive origin and hold diagnostics

`STATUS_PUBLIC_ORIGIN` is an optional exact scheme/host/port origin, validated at
startup; it permits TLS/Host-rewriting proxies without trusting forwarded headers
or disabling source-IP/token validation. Reject credentials, paths, wildcards,
queries/fragments and invalid ports. Normalize hostname case/default ports using
browser origin semantics. Split origin/configuration errors from expired-token
errors; a known 4xx rejection was never queued and must not imply uncertain success.

`record_checks` provides current retirement details alongside the original reason.
Redact human detail values, preserve opaque record/revision tokens and read only
current bookkeeping on HTTP requests. Probes stay in the isolated background
collector. Report four-folder capability failures with recreation/UID/mount
troubleshooting; no request, modal or refresh may initiate a permission probe.
Confirm the exact probe name is absent after unlink and never unlink a replacement.

## Paginated monitoring (v2.0)

Retain and return at most 100 recent decisions within 30 days; render five per page with First,
Backward, Forward and Last controls. Navigation is browser-only over cached
history, makes no API calls, and preserves the page number through refresh.
Clamp the page when history shrinks; empty/unavailable/single-page states disable
unavailable controls. Use semantic navigation, accessible names/status, keyboard
focus and the approved responsive spacing/palette. No schema reset or historical
backfill is required; previously pruned rows cannot be recovered.

Query warning/error issues only within the inclusive last-24-hour window and
exclude future timestamps. Preserve the per-severity visibility cap and the
independent rolling metrics/audit retention. Refilter cached issue timestamps in
the browser so an aging/stale snapshot cannot display out-of-window records.
Test exact time boundaries, future rows, retention/restart ordering, all four
controls, page preservation/clamping, zero/one/partial/twenty-page history, safe text
rendering, desktop/mobile overflow and console/CSP health.

## Warning groups (v2.2)

Warnings/errors have independent ten-card pagination with the same four controls
as recent activity. Keep valid page selection across refresh and clamp it after
expiry/shrink. Backend and browser both enforce last-24-hours and exclude future
events. SQL groups exact messages by severity with first/last timestamps and
occurrence counts. Return the latest 100 groups of warnings and 100 of errors;
retention is bounded to 1,000 events per severity. Older details pruned by prior
versions cannot be recovered. Rolling metric counters still count emitted
events, not unique problems or files; grouping never erases those counters.

Cards separate type, file/download, reason, action, retry/attempt and recovery ID
using the approved cyan/amber/green/purple palette and safe DOM text. Do not show
full filesystem paths on warning cards. Keep exact paths in private audit logs
and saved evidence. The reported orphan-quarantine warnings are real safety
holds, not normal cleanup; repeated attempts on the same retained file can
produce many warnings in versions before v2.5. Never weaken saved identity
checks to silence them. In v2.5 an unchanged orphan incident warns once across
retries and restarts; a changed reason or recurrence after recovery warns again.
Historical events and rolling counters remain intact and expire normally.
Routine rejection candidates, successful NFS compatibility and deletion settle
waits are INFO rather than warnings. Routine orphan scans are DEBUG.
Read current `orphan_failures` without modifying them; display a bounded list in
retry details and its count. Handle older journals without that table. Notification
deduplication must not hide ongoing safety holds after history expires.

The pager counts groups separately from their repeated events and explains when
all groups fit on one page. Disabled pagination controls use a non-wait cursor;
only an actual refresh displays a waiting cursor. Test real clicks across several
pages; a large event count alone need not create a second page.

Test grouping/counts, retained limits, expiry/future filtering, privacy redaction,
reported filenames with spaces, all navigation boundaries, refresh/shrink,
malicious strings as text, desktop/mobile overflow and clean browser console.

## OMV media backup status (v3.0)

The navy/cyan backup panel reads the existing host marker's bounded `media_backup`
payload. OMV publishes sanitized observations through the restricted agent; the
agent checks container identity and adds observed running states. Marker reads
remain cached/read-only; no browser route starts SMART, transfers or maintenance
jobs. The confirmed cancellation route described below only queues intent for
OMV to validate; HTTP cannot restore applications directly.
Only fixed fields, numeric measurements and filename basenames cross the boundary;
full paths, serials, kernel diagnostics, keys and arbitrary exception text stay
private. The marker limit is 64 KiB; public backup payload is capped at 48 KiB.
Keep stale/missing/last-good readings explicit, transfer progress separate from
coverage, and preserved details state on refresh. Test unavailable, idle, running,
paused, failed and stale snapshots at desktop/mobile widths, including malicious
filename text, temperature SVG, refresh and disclosure controls. See [backup workflow](media-backup.md).

USB power/monthly fields are sanitized cached observations only. Display the
observation timestamp, connection/mount/power state, standby result, explicit power
errors and historical measurement timestamps/temperatures. Never issue power,
SMART, mount or capacity probes while rendering/requesting status. Verify sleeping,
disconnected, unsupported-probe and stale states on desktop/mobile; monthly size/
timestamp results must not claim checksum verification.

## SnapRAID dashboard (v3.3)

Layout order: Activity overview / Pending work, SnapRAID results & drive health, Recovery Readiness,
then Storage maintenance & media backup. Deletion & retry details and Record
recovery are removed, including their browser action handlers and archive dialog.
The archive endpoint, automatic retirement and private evidence remain compatible.
Earlier sections describing these removed panels are historical backend contracts,
not instructions to recreate them.

OMV projects cached journal observations into `snapraid_status` and retains the
last sync and scrub outcomes independently across sessions. Manual USB sessions
do not create synthetic sync results from their scheduling placeholder. Successful durations
use the existing job timings; completed failed script attempts have separately
recorded elapsed seconds. Unlaunched/interrupted/legacy durations stay unavailable.
Job result timestamps mean observed results, not reconstructed completion dates.
Sync and scrub results live in one card. A failed or cancelled latest result can
show the distinct last successful time beneath it. Scrub coverage lives in
Recovery Readiness, and checks below it are collapsed until expanded.
The last scan's numeric diff counts describe **the pre-sync observation**, not
current pending changes. Scrub coverage uses the existing healthy status parser;
a failed new reading displays unavailable, without changing catch-up policy.
The helpers have no reliable live scan counter, job percentage or ETA: omit
these unavailable fields rather than infer them from historical timings. The active phase is
published before execution, and final/failure observations at the end of a tick.

The last scheduled SMART check supplies logical array drive labels and classified
health, including mapped drives whose readings failed. Good/warning/bad use the
approved green/yellow/red tints and visible text; incomplete checks show Unknown
except for positively observed bad drives. Failed discovery retains known drive
labels as Unknown. No device paths, serials or raw error strings are published.
Each reading keeps its observation timestamp; a new publication is not a new
SMART check. Historical readings remain explicit; publications older than 180
seconds are marked stale, as during a long synchronous SnapRAID job.

SnapRAID error history sits below the drive tiles and shows five incidents per
page, newest first. Expand a row for any recorded data, I/O or file counts,
unrecoverable or remaining errors, and the verification scrub result. Automatic
repair times come from verified repair records. Operator clearance has its own
timestamp. Missing counts, times and drive attribution stay unknown. The
dashboard shows up to 20 recent incidents from the existing OMV ledger and
numeric unmarked scrub errors retained in the OMV journal. When the existing
8-KiB status limit is tight, the oldest displayed rows are omitted. The private
repair ledger retains its original history and stays on OMV.

The Recovery Readiness card uses the same cached status. A recent registered
preflight can attest to observed mounts and identities and report the configured
number of parity levels. That number describes configuration. Last successful
sync and scrub timestamps survive later failed or cancelled attempts. The scrub
bar measures array blocks scrubbed at least once as reported by SnapRAID. Oldest
scrub age and sampled drive temperatures are displayed when available.
Missing or partial observations leave the relevant check Unknown. A last-known
critical observation remains visible after its timestamp ages out. The browser
uses a 26-hour window for daily observations and eight days for weekly scrub
recency. These display windows do not alter scheduling or recovery decisions.

`array_status:BASE64 SESSION` is an additive, read-only, session-matched verb on
the existing restricted SSH channel. The agent validates fixed keys, numeric
bounds, enumerated phases/health, at most 64 logical drive labels (256 characters
of a restricted printable alphabet each) and an 8-KiB public payload before
saving the marker. No Docker control, inspection or hardware query is triggered
by this verb. HTTP reads still only read the bounded marker. Array publication has a 30-second SSH deadline. Publication failures
warn and cannot authorize/block jobs or restoration. USB enablement is irrelevant.

Upgrade the media host helper/container first, then the OMV helper with the normal
installers **outside active maintenance**. Older peers reject the additive verb;
the card stays unavailable until both helpers are upgraded and a maintenance tick
publishes observations. Existing journals are extended in place; never reset them.
No configuration, new schedule, privileges or mounts are required.

Validate `tests/test_snapraid_dashboard.py`, maintenance/protocol tests, status
HTTP tests and the full root suite. Browser-check desktop/mobile order, tints,
missing/incomplete/stale observations, malicious text, refresh and pagination.

## Dashboard refinements (v3.5)

The visible title is **Media Manager**, its description is **Download Protection
& Media Management**, and the policy panel is **Download Removal Rules**.
Internal repository/container/logger/HTTP identities remain unchanged.

Drive probes publish `filesystem_id` from `fstat` of the already-opened directory.
A capability failure after opening carries this same observed identity, but
keeps `ok=false`; an unopened/unidentified path cannot be grouped. The browser
combines equal identities into one logical-medium entry, shows capacity once
(minimum observed free and total values for quotas/intervening writes), and
keeps per-folder results in an expandable list. Any failed member marks the group
failed. All configured scope probes still run independently. Grouping never
implies shared permissions or authorizes cleanup; capacity/path similarity is
insufficient. The HTTP path still cannot initiate probes, including identity checks.

Each warning/error is a native details/summary disclosure, closed by default,
with a top-right chevron and visible severity, title and observation time. Its
fields expand independently through mouse or keyboard input. Refresh/page changes
retain open state keyed by exact severity/message, bounded by current issue groups;
expired groups clear their state. Warning pagination remains ten groups per page.

Recent downloads use five rows per page, retaining the existing 100-decision cap.
Backend queries and browser cached-data filtering both enforce the inclusive last
30 days and exclude future timestamps. Logging prunes expired activity at startup
and at ordinary prune intervals; HTTP reads never prune/write. Preserve private
audit history, metric/issue retention and the absence of synthetic backfill.
Keep First/Backward/Forward/Last correct after expiry/shrink, refresh and zero rows.

Pre-sync scan counts hide `equal` and numeric zero values, capitalize each
remaining label and put each on a separate line. No changes recorded means an
available observation with no remaining positive change counts; missing scan
observations remain Unavailable. Raw numeric policy evidence stays unchanged.

Validate real temporary-file identities and failed probes, 30-day boundaries,
future rows, restart/pruning and no-write reads with tests/test_status_v35.py.
Browser-check grouped media with mixed permissions/failures, separate unidentified
media/equal capacities, one capacity per group, warning arrows and keyboard/refresh,
independent pagers, expiry/clamping, scan empty/unavailable states, hostile strings,
console/CSP and desktop/mobile layout using disposable observations only.

## Scheduled tasks and USB power status

The card below Download Removal Rules lists configured Eastern hold/sync times,
normal weekly or saved daily catch-up scrub mode/thresholds, configured weekly
backup day, following-Monday monthly verification (or explicit legacy combined
mode), daily USB SMART time, array SMART
ordering, USB power-cycle ordering, app restoration, coordinator/watch intervals,
Guard polling/import rechecks and diagnostic/browser refresh intervals. Values
come from runtime constants and validated configuration, not illustrative data.
Active sessions retain frozen backup settings; inactive sessions show current
configuration. Coverage failures retain and label saved catch-up mode. Displaying
a schedule does not confirm that the corresponding host cron job is enabled;
paused/disabled host scheduling must be reviewed on the host. Missing or stale
helper publications remain explicit and do not invent a schedule.

`schedule_snapshot` projects fixed numeric timing/weekday/threshold fields and
booleans, and `validate_schedule_status` strictly checks the complete allowlist
inside the existing 8-KiB `array_status` bound. There is no new action route,
remote cron query, device access, probe or daemon heartbeat update. Upgrade both
host helpers outside maintenance to publish the fields; old/missing fields leave
the new card unavailable. Existing job plans and device policies are unchanged.

The backup card prominently labels cached USB Active (including spinning idle),
Standby, Unknown or Disconnected, alongside mount state and the power record
update time. These are saved observations, not a live read or assurance the disk
has stayed in that state. Requests and refreshes cannot wake/query the device.
Keep physical unknown/disconnected states distinct from verified standby, and
continue showing power failure details. Routine Pushover completion messages
omit USB shutdown commentary while existing failure reporting remains.

## v3.7 disclosures and USB health

Scheduled tasks uses a native `details` disclosure, closed on initial load, with
its configured/stale status visible in the card header. Refresh updates its rows
without replacing the disclosure or changing the operator's open state.

The backup card adds one USB tile using the array SMART Good/Warning/Bad colors.
Select the newest timestamped cached health report from active progress, independent
health, last attempt or last success. Never substitute a power-record timestamp.
Failed SMART or a failed health monitor with an otherwise passed measurement is
Bad; passed measurements with nonzero historical counters or warning temperature
are Warning; other passed measurements are Good. Pending/uncorrectable sectors
are Bad even on older reports without the monitor failure flag. Missing/disabled/
unavailable measurements remain neutral Unknown, never fall back to an older Good.
Show the report/sample observation time explicitly; cached health is not live.

Hide missing scrub/backup coverage percentages and missing/inactive ETA entirely.
Keep real zero percentages/ETA and available transfer progress. No probe, public
payload field, job policy or privilege is added. Browser-check all four USB states,
newer independent/failed readings, collapsed/keyboard/refresh behavior and responsive
layout with fixture data only.

## Monthly Monday verification status

The schedule payload adds bounded `monthly_weekday` and `monthly_after_backup`
fields; old cached publications retain their old combined timing text. New helpers
show Monday after the first successful scheduled backup, after that day's SnapRAID
work. Scheduled verification and source-backup dates are fixed ISO dates, not
estimates or implied completion. Pending/missed/failed monthly outcomes stay
explicit. The backup panel and USB tile consume `last_verify` independently of
weekly backup reports; no raw inventory ID, filename/path or source listing crosses
the host boundary. `operation` distinguishes verification from copying. Rendering
and HTTP reads remain cached and cannot open a manifest or query hardware.

## USB telemetry and preview (4.0)

For managed backup drives, OMV publishes USB power and mount state once per
minute even when the dashboard is closed, independently of long
maintenance jobs. The browser refresh reads host-published telemetry only; it
never queries disks. The summary below the tiles shows observation times, with stale values
marked last-known/unverified after 150 seconds. SMART remains the last scheduled
measurement and may legitimately be unknown before a recorded check. All USB
and SnapRAID tiles have equal compact two-row dimensions at each responsive size.
Keep labels and status inside the tiles; show USB timestamps below them so no
extra height is reserved under drive status text. Long labels use ellipsis and
retain their full text in a title attribute.

A separate example report disclosure opens when no real report is available.
Every example is labeled; samples never overwrite partial legacy results, device
observations, configuration or history. Missing telemetry is not evidence that
backup is disabled.

## Visible-tab demand for free space and optional USB telemetry

Each visible tab attaches `X-Media-Manager-Viewer` (32 lowercase hex characters)
and `X-Media-Manager-Visible: 1` to its normal ten-second `/api/status` GET.
Hiding/closing sends a best-effort HEAD on the same path with visibility zero,
releasing only that tab. Ordinary status reads without these headers do not
register a viewer. The HTTP path updates memory only; a background publisher
writes the aggregate lease within five seconds, retrying failures. A warning in
the page identifies missing/rejected viewer headers or state-storage failures.
The response's `usb_monitor` fixed flags expose registration/publication health
without IDs, filesystem paths or raw errors.

This read-only demand hint does not require an action token or compare the
browser Origin with the upstream Host, which Nginx may rewrite. The actual peer
allowlist still applies. Non-safelisted custom headers cannot be attached by
cross-origin browsers without preflight; the server grants no CORS access and
rejects cross-site Fetch Metadata. Archive actions and the legacy POST heartbeat
retain their strict Origin/token checks. Abrupt disconnects expire after 45 seconds. Tabs do not create
additional USB queries: OMV shares one calendar-minute attempt across all viewers.
The USB observer requires a visible-tab lease only when the standby watch is
disabled. For managed USB drives the observer includes the bounded wake history
with its regular telemetry. Free-space observation still requires viewer demand.

HTTP responses never wait for OMV. Root telemetry reads and viewer demand
cannot alter maintenance holds. Recent device observations survive unrelated
maintenance snapshot refreshes; newer actual lifecycle observations replace them.
The compact tiles and below-tile timestamps remain unchanged.

## Polling-card free space

The polling card immediately after uptime displays the media array's available space
from a dedicated viewer-gated read of the configured downloads filesystem. The operator confirms
this filesystem is the same as the media array. Never sum cleanup aliases or
substitute state/USB capacity. Use binary units shared with Drive access (for example, `Media Array: 3.2 TiB Free`),
retain genuine zero, mark cached stale values and show unavailable when the check
is missing/failed or the metric is invalid. Rendering never triggers a probe.

During app restoration, the maintenance marker stays active throughout the
60-second Sonarr/Radarr startup grace. Show that existing detail and keep processing
suspended in the UI; do not infer that Media Manager resumed merely because app
containers are running. Arr diagnostics remain suppressed until the marker clears.

## USB space needed to complete backup

After capacity omissions, the Storage maintenance & media backup card shows an
estimate of additional USB capacity, the number of files still needing backup
and their remaining logical data size. The estimate includes the configured
reserve, allocation rounding, copy headroom and staging scratch. It follows the
actual movie-first order and includes unattempted TV files. It is independent of
any missing progress percentage/ETA. Saved results remain available after standby
and during later verification; old reports without these measurements omit them.
The UI labels it as an estimate from the last backup inventory, not a live source
scan or guarantee of filesystem allocation/reclaim.

## Shared visible-viewer schedule for free space

The media-array space cache uses the same short visible-tab lease as USB mount
and power monitoring. A separate background thread attempts one read per calendar
minute while the lease is active. Hiding/closing the last tab stops further
attempts; abrupt browser loss expires after 45 seconds. Existing in-flight reads
may finish. The next active-view minute refreshes stale data. No click/GET/POST
waits for storage or launches the query synchronously.

`--space` only opens the configured downloads directory without following links
and reads filesystem capacity, with a ten-second child timeout. Other diagnostics
continue independently; their daemon collection omits capacity reads for the
download mapping and cleanup aliases. State capability/space checks are unchanged.
Drive access reuses the independent cached reading. Browser freshness comes from
this observation, not the unrelated service/diagnostic cache timestamp. Legacy
manual diagnostics retain explicit full-space collection.

## Retained live readings

The three live monitors retain their last successful value during idle periods,
failed queries and app/browser restarts. Array space is persisted in the app's
state directory, with its source-path binding and original observation time. OMV
persists USB last-known power/mount values in its private observer directory,
bound to the registered drive. Each USB field has its own successful timestamp.
Failed/unknown observations do not advance those times or erase known values;
raw telemetry remains available separately for diagnostics and safety.

After 150 seconds or an unconfirmed check, free-space values keep the same text
with a slightly darker color. USB power/mount tiles keep their values and tints
and show a small accessible exclamation icon at top right. Hover/focus context
retains observation times. Before any known value exists, USB tiles show Waiting.
SMART may still be Unknown independently. Timers age these indicators during a
connection outage without issuing additional probes or changing the viewer lease.
These display caches never make a stale reading into authorization for work.


## Lidarr and compact status cards

The service grid includes qBittorrent, Sonarr, Radarr, Lidarr and Storage. Each
card contains only its name and connection/access state; diagnostic details stay
in the cached API response. Columns adapt to desktop, tablet and mobile widths.
The optional Lidarr URL/key pair is collected through the installer or configured
as `LIDARR_URL` and `LIDARR_API_KEY`. Only the background diagnostic collector
reads its authenticated `/api/v1/system/status`; maintenance suppresses this check.
This does not enroll music torrents in Guard processing.

The USB SMART tile now sits alongside array drives, labeled **USB**, using the
same two-row renderer, dimensions and actual Good/Warning/Bad/Unknown tints. Its
last measurement time appears with the SMART observations. USB mount and power
remain below in the backup card with their existing cached live behavior. No new
SMART queries are triggered by moving the tile.


## Guarded failure reasons (v4.6)

The restricted array-status payload accepts an optional printable
`failure_reason` of at most 600 characters. Derive it only from the journal's
controlled guarded failure reason; replace filesystem paths with `[local path]`
before publication. The receiving validator rejects path separators. No raw
command output, private audit paths, UUIDs, tokens or configuration dumps cross
this field. Show it as text in the existing SnapRAID status line, using the
approved warning tint. Clear it when no active job failure remains; refreshing
must only read cached status. Exact local diagnostics and actual log destinations
remain in the private coordinator audit/journal and administrator alerts.

## Maintenance cancellation controls (v4.7)

The existing restricted array payload adds a bounded `control` object with an
opaque revision, eligibility, phase and request disposition, plus a fixed
`last_cancellation` date/timestamp. Sync/scrub phases/results may be `cancelled`;
never render them as Successful. HTTP GET still reads cached status only.

POST `/api/maintenance/cancel` requires the actual peer allowlist, exact configured
origin/Host, per-process CSRF token, JSON of at most 1 KiB, explicit worker-stop
confirmation and the current public revision. It writes one bounded nofollow
spool entry beside STATE_DB under a server mutex; no probes, SSH or Docker actions
occur in HTTP. Root treats the spool as untrusted and only relays fixed identifiers
for its current session. OMV owns worker/array checks and cancellation recovery.
Preserve dialog initial Keep Maintenance focus, Escape/dismissal, disabled submit
until confirmation, uncertain transport feedback, textContent rendering and the
approved palette. See [cancellation](maintenance-cancellation.md).

## Library management (v5.0)

The media-host agent validates a nonce and a fixed count-only library summary before writing media-library-status.json. The HTTP route reads at most 4096 bytes. No credentials, titles, file paths, job controls or database access reach the browser. See [library operations](library.md).
