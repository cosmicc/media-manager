# Web status design and validation

The layout reference is [status-concept.png](status-concept.png); the approved
colors are [status-palette.svg](status-palette.svg). Both are project assets.
The concept was created with the built-in image generation tool from this brief:

> Single-page media-manager operational dashboard, no navigation or separate
> frontend service. Dark navy background, slate surfaces, cyan accents, green
> health, amber waiting, red errors. Uniform spacing and system typography.
> Header and refresh control; polling strip; qBittorrent/Sonarr/Radarr/storage
> summaries; rolling 6/12/24-hour totals; recent download table; pending work;
> warnings/errors; drive access/free space. Plain HTML/CSS implementation with
> no third-party assets. Example values are design fixtures only.

The implementation was compared visually with the concept at a 1536×1024
desktop viewport and checked at 390×844 mobile. The Browser plugin was not
available, so Playwright used the installed Chromium browser. Both the concept
and rendered screenshots were inspected with `view_image`.

Comparison points: navy/slate/cyan tokens, system type hierarchy, consistent
panel gutters/borders, four service summaries, activity/pending column balance,
tabular recent-download decisions, warning/drive sections and responsive
stacking. The browser version retains the concept's visual structure while
adding actual operational details and explicit coverage/freshness notes.
Production strings differ deliberately from the fixture's abbreviated copy:
connection check times, partial history, settings, safe read-only checks,
persisted timers and retry eligibility are stated precisely. Error count zero
is neutral. Additional drive and pending rows extend the single page vertically;
there are no extra routes or management controls.

Validated interactions: refresh, all three statistics windows, expandable
download details, first-snapshot loading, unavailable history, stale cached
data, lost HTTP connection, automatic retry and hostile text rendered inert.
Desktop/mobile have no page overflow. There were no application console errors
or CSP violations; an intentional aborted-request test produced only the
expected browser network error. UI data came exclusively from disposable
fixtures. Temporary screenshots/browser fixtures are not release assets.

The v2.0 update keeps this palette and layout while adding a wrapping ten-row
pagination bar for up to 100 recent decisions. First/Backward/Forward/Last have
keyboard focus and disabled boundary states. Warning/error display now covers
the last 24 hours. Desktop/mobile validation includes page navigation, refresh
preservation, clamping after shorter snapshots and empty/unavailable history.

## v3.0 reference refresh

The retained `status-concept.png` filename now contains a captured v3.0 dashboard
with media-manager branding and the integrated backup panel, replacing the older
branded concept. The screenshot uses disposable example data, including deliberate
unavailable sections; it is a design reference, never live status or application
defaults. The navy/cyan palette and responsive layout remain unchanged.

## v3.3 dashboard validation

Keep the approved navy/cyan palette. SnapRAID results and semantic per-drive
SMART tiles precede activity; the backup card follows activity/pending work.
The two deletion/recovery detail cards and archive dialog are removed. The v3.0
reference image remains historical rather than describing the v3.3 card order.
Playwright with installed Chromium (Browser plugin unavailable) checked disposable
fixtures at 1536×1024, 390×844 and 768×844: order, uniform spacing, drive tints,
no overflow, refresh preserving pagination, disclosure controls, missing/loading,
stale/incomplete data, malicious strings rendered as text and clean console.
Production SnapRAID/disks were not contacted. Temporary screenshots are QA
artifacts, not application defaults or release assets.

## v3.5 dashboard validation

The approved navy/cyan palette now accompanies the Media Manager header,
Download Protection & Media Management description and Download Removal Rules
panel. Logical-filesystem Drive access groups show capacity once and retain
independent per-folder checks/failures. Warning/error summaries use top-right
native disclosure arrows; recent downloads show five rows within thirty days.
Pre-sync scan changes are capitalized separate lines without equal/zero counts.

Playwright with installed Chromium (Browser plugin unavailable) checked disposable
fixtures at 1536×1024, 390×844 and 768×844. Verified titles, scan positive/zero/
unavailable states, filesystem identity grouping, equal capacity on distinct media,
unidentified media, aggregate/per-folder failure visibility, capacity counts,
five-row paging through twenty pages, boundary/expired/future data, shrink/clamp,
refresh preservation, independent ten-group warning paging, arrow clicks,
keyboard expansion/collapse, inert hostile strings, no overflow and clean
console/CSP. Screenshots were visually inspected. Production services, disks and
permissions were not contacted; temporary screenshots remain QA artifacts only.

## Scheduled task and USB status validation

The Scheduled tasks card follows Download Removal Rules using the approved
navy/cyan palette, a two-column desktop table and stacked mobile task rows.
It reports configured Eastern schedules and conditional phase order, saved
weekly/catch-up mode, standby verification timing and monitoring cadences;
missing/stale/disabled observations stay explicit. The backup card shows cached
USB Active/Standby/Unknown/Disconnected state and the power-record timestamp.

Playwright with installed Chromium (Browser plugin unavailable) verified local
fixtures at 1536×1024, 768×844 and 390×844: placement, configured/custom/disabled/
missing schedules, saved catch-up mode with unavailable coverage, USB power and
mount labels, existing disclosures and pagers, no overflow and clean console/CSP.
Desktop/mobile schedule screenshots were visually inspected. Browser requests
used cached fixtures only and did not query or wake a physical USB device.
