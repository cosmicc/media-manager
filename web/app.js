"use strict";

// All remote strings enter the page through textContent. No log/API HTML is parsed.
const $ = (id) => document.getElementById(id);
const node = (tag, text, className) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
};
const timeFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  timeZoneName: "short",
});
const fullParts = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/New_York",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "longOffset",
});
function fullTimestamp(date) {
  const parts = Object.fromEntries(
    fullParts.formatToParts(date).map((part) => [part.type, part.value]),
  );
  const zone = timeFormat
    .formatToParts(date)
    .find((part) => part.type === "timeZoneName").value;
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second} ${zone}${parts.timeZoneName.replace("GMT", "").replace(":", "")}`;
}
let current = null;
const lastUsbDisplay = {power_state: null, mounted: null};
let lastArraySpaceDisplay = null;
// Each tab renews its own lease; hiding/closing it cannot stop another viewer.
const usbViewerId = Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('');
function viewerHeaders(visible = !document.hidden) {
  return {'X-Media-Manager-Viewer': usbViewerId,
          'X-Media-Manager-Visible': visible ? '1' : '0'};
}

function releaseViewing() {
  // Best effort only: disconnected tabs also expire after 45 seconds. This uses
  // the normal read-only status path, without Origin/CSRF-dependent POSTs.
  void fetch('api/status', {method: 'HEAD', headers: viewerHeaders(false),
    cache: 'no-store', keepalive: true, signal: AbortSignal.timeout(5000)}).catch(() => {});
}
let hours = "12";
let busy = false;
let lastFetch = 0;
let connectionError = false;
let activityPage = 0;
let issuesPage = 0;
let snapraidHistoryPage = 0;
let snapraidHistoryRenderKey = null;
const ACTIVITY_PAGE_SIZE = 5;
const ISSUE_PAGE_SIZE = 10;
const SNAPRAID_HISTORY_PAGE_SIZE = 5;
const ACTIVITY_WINDOW_SECONDS = 30 * 86400;
const expandedIssues = new Set();
const ACTIVITY_LIMIT = 100;
function stamp(at) {
  const time = node("time", timeFormat.format(new Date(at * 1000)));
  time.dateTime = new Date(at * 1000).toISOString();
  time.title = fullTimestamp(new Date(at * 1000));
  return time;
}
function duration(seconds) {
  if (seconds == null || seconds < 0) return "—";
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  return `${Math.floor(seconds / 86400)}d ${Math.floor((seconds % 86400) / 3600)}h`;
}
function size(bytes) {
  if (!Number.isFinite(bytes)) return "—";
  return bytes >= 2 ** 40
    ? `${(bytes / 2 ** 40).toFixed(1)} TiB`
    : `${(bytes / 2 ** 30).toFixed(1)} GiB`;
}

function renderArrayFreeSpace(data, now = data.served_at || Date.now()/1000) {
  // The operator's media array shares the downloads filesystem. Select its
  // original cached observation, never sum cleanup aliases or include state/USB.
  let drive = data.media_array_space ?? data.drives?.find(item => item.name === "Downloads mapping / free space");
  const label = $("array-free-space");
  let retained = false;
  if (drive?.ok === true && Number.isFinite(drive.free_bytes) && drive.free_bytes >= 0) lastArraySpaceDisplay = {...drive};
  else if (lastArraySpaceDisplay) { drive = lastArraySpaceDisplay; retained = true; }
  if (drive?.ok !== true || !Number.isFinite(drive.free_bytes) || drive.free_bytes < 0) {
    label.textContent = "Media Array: Unavailable";
    label.className = "";
    label.title = "Waiting for a successful downloads filesystem space check.";
    return;
  }
  const bytes = drive.free_bytes;
  const stale = retained || (data.media_array_space ? drive.stale === true
    || !Number.isFinite(drive.observed_at) || now - drive.observed_at > 150 || drive.observed_at > now + 30
    : data.stale === true || Boolean(data.collection_error) || data.cache_age_seconds > 180);
  label.textContent = `Media Array: ${size(bytes)} Free`;
  label.className = stale ? "live-reading-old" : "";
  label.title = `Media array / downloads filesystem · ${stale ? "last-known" : "cached"} available space (binary units, matching Drive access). Checked every minute while a dashboard tab is visible.`;
  if (Number.isFinite(drive.observed_at)) label.title += ` Observed: ${fullTimestamp(new Date(drive.observed_at * 1000))}.`;
}
function stateText(text, state) {
  const span = node("span", undefined, state);
  span.append(node("span", undefined, "dot"), document.createTextNode(text));
  return span;
}
function empty(parent, text) {
  parent.append(node("p", text, "empty"));
}
function decisionColor(decision) {
  if (decision === "Rejection candidate") return "bad";
  if (decision === "Dry run") return "dry";
  return ["Cleaned", "Validated"].includes(decision) ? "good" : "warn";
}
// OMV observations arrive through the host's existing cached maintenance marker.
// Refreshes render text and graphs only; this panel has no control endpoints.
function backupDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds >= 86400) return `${Math.floor(seconds/86400)}d ${Math.floor(seconds%86400/3600)}h`;
  if (seconds >= 3600) return `${Math.floor(seconds/3600)}h ${Math.floor(seconds%3600/60)}m`;
  if (seconds >= 60) return `${Math.floor(seconds/60)}m ${Math.floor(seconds%60)}s`;
  return `${Math.floor(seconds)}s`;
}
let cancellationRevision = null;
let cancellationSubmitting = false;
let queuedCancellationRevision = null;
function renderMaintenanceControl(maintenance) {
  const control = maintenance?.snapraid?.control;
  const button = $("cancel-maintenance");
  button.hidden = !maintenance?.active || !control?.eligible;
  button.disabled = cancellationSubmitting;
  const status = $("cancel-maintenance-status");
  if (control?.phase === "complete") {
    status.textContent = "Session cancelled. Original application states are restored; remaining jobs were not run.";
    queuedCancellationRevision = null;
  }
  else if (maintenance?.active && control?.result === "refused") status.textContent = "Cancellation refused by OMV. The hold remains active; review workers and array health before trying again.";
  else if (["checking", "restoring"].includes(control?.phase)) status.textContent = "Cancellation is in progress. The hold remains until health checks and application startup verification complete.";
  else if (maintenance?.active && control?.revision === queuedCancellationRevision) status.textContent = "Cancellation queued; awaiting OMV safety checks.";
  else {
    status.textContent = queuedCancellationRevision ? "Maintenance changed; the previous request no longer applies." : "";
    queuedCancellationRevision = null;
  }
}
// Field age is based on the original observation, never the publication time.
function renderRecoveryReadiness(maintenance, now) {
  const data = maintenance?.snapraid;
  const metrics = $("readiness-metrics"), checks = $("readiness-checks");
  metrics.replaceChildren();
  checks.replaceChildren();
  const integrity = data?.integrity;
  const coverage = data?.coverage;
  const smart = data?.smart;
  const fresh = (at, hours = 26) => Number.isFinite(at) && at <= now + 60 && now - at <= hours * 3600;
  const lastSuccess = job => data?.last_success?.[job] ?? (data?.jobs?.[job]?.status === "complete" ? data.jobs[job].at : null);
  const sync = lastSuccess("sync"), scrub = lastSuccess("scrub");
  const current = data?.current_jobs || {};
  const phase = Object.entries(current).find(([, value]) => value === "running")?.[0];
  const held = maintenance?.active && (data?.failure_reason || Object.values(current).includes("failed") || data?.control?.result === "refused");
  const bad = Number.isSafeInteger(integrity?.bad_positions) ? integrity.bad_positions : null;
  const repair = data?.repair;
  const inProgress = maintenance?.active && ["assessing", "rereading", "reserved", "verifying"].includes(repair?.stage)
    && now - data.updated_at <= 180 && !held;
  const repairHeld = repair && !["verified", "resolved"].includes(repair.stage) && !inProgress;
  const failingDrive = smart?.drives?.some(drive => drive.status === "bad");
  const warningDrive = smart?.drives?.some(drive => drive.status === "warning");
  const blocked = held || repairHeld || (!inProgress && bad > 0) || failingDrive;
  const heading = $("readiness-state");
  heading.textContent = blocked ? "Blocked / critical" : inProgress ? "Repair in progress"
    : warningDrive && fresh(smart.at) || repair?.prior_read ? "Attention" : "Unknown / stale";
  heading.className = blocked ? "error" : warningDrive ? "warn" : "note";
  $("readiness-reason").textContent = blocked
    ? (held ? "See the maintenance hold above and review the OMV coordinator log." : repairHeld
      ? "An integrity incident requires review of the private OMV repair logs." : bad > 0
      ? "SnapRAID reported bad positions. Review the guarded logs." : "The last SMART check reported a critical disk issue.")
    : phase ? `Maintenance phase: ${phase}. Observations update after the job.`
      : "Cached checks describe the last scheduled observations. Current recovery confidence is unverified.";
  function metric(label, value, at) {
    const item = node("div", undefined, "backup-metric");
    const detail = node("dd", value);
    if (Number.isFinite(at)) {
      if (value) detail.append(document.createTextNode(" · "));
      detail.append(stamp(at));
    }
    item.append(node("dt", label), detail);
    metrics.append(item);
  }
  metric("Configured fault tolerance", integrity?.parity_levels
    ? `${integrity.parity_levels} ${integrity.parity_levels === 1 ? "disk" : "disks"} (configured)` : "Unknown",
    integrity?.registered_at);
  metric("Known bad positions", bad === null ? "Unknown" : String(bad) + (fresh(integrity.at) ? "" : " (last observed)"), integrity?.at);
  if (repair) {
    const state = repair.stage === "verified"
      ? repair.repaired === 0 ? "Reread verified. No repair performed."
        : `Verified ${repair.repaired} repaired positions and ${repair.files} data files`
      : repair.stage === "resolved" ? "Resolved after operator review" : repair.stage;
    metric("Last integrity incident", `${state} · ${repair.role || "unattributed disk"} · ${repair.id}`, repair.at);
  }
  const percent = coverage?.unscrubbed_percent;
  const showCoverage = Number.isFinite(percent) && percent >= 0 && percent <= 100;
  const progress = $("readiness-progress");
  progress.hidden = !showCoverage;
  if (showCoverage) progress.value = 100 - percent;
  else progress.removeAttribute("value");
  const coverageLabel = $("readiness-coverage");
  coverageLabel.textContent = showCoverage
    ? `${100 - percent}% of array blocks scrubbed at least once (${percent}% never scrubbed)` +
      (fresh(coverage.at) ? "" : " · last known sample")
    : "Unknown";
  if (Number.isFinite(coverage?.oldest_days)) {
    coverageLabel.append(document.createTextNode(` · oldest verified block was scrubbed ${coverage.oldest_days} days before this sample`));
  }
  if (Number.isFinite(coverage?.at)) coverageLabel.append(document.createTextNode(" · "), stamp(coverage.at));
  function check(label, severity, detail, at) {
    const row = node("li");
    const explanation = node("div", label + ". " + detail);
    if (Number.isFinite(at)) explanation.append(document.createTextNode(" · "), stamp(at));
    row.append(node("strong", severity[0].toUpperCase() + severity.slice(1), severity), explanation);
    checks.append(row);
  }
  const registered = fresh(integrity?.registered_at);
  check("Registered data and parity devices", registered ? "pass" : "unknown",
    registered ? "The guarded preflight found the registered mounts" : "No recent verified registration observation", integrity?.registered_at);
  check("Filesystem UUIDs and mount identities", registered ? "pass" : "unknown",
    registered ? "Matched guarded registration at preflight" : "Fresh identity evidence is unavailable", integrity?.registered_at);
  check("Parity accessibility and usability", "unknown", "An independent recoverability result is unavailable");
  check("Content files and recovery copy", "unknown", "No verified recovery metadata copy is recorded");
  check("Recorded bad positions", bad > 0 ? "fail" : bad === 0 && fresh(integrity.at) ? "pass" : "unknown",
    bad === null ? "No complete status observation" : bad > 0 ? "Review the recorded integrity incident" : "The last valid status was clear");
  const latestSync = data?.jobs?.sync;
  check("Later sync or repair interruption", held && current.sync === "failed" ? "fail" : "unknown",
    latestSync?.status === "failed" ? "Review the failed sync above" : "No independent repair verification result");
  check("Unsynchronized changes", "unknown", "Current diff is unavailable. See the pre-sync scan above.");
  const smartPass = smart?.complete && smart.drives?.length && smart.drives.every(drive => drive.status === "good");
  check("SMART health", failingDrive ? "fail" : fresh(smart?.at) && smartPass ? "pass"
    : fresh(smart?.at) && warningDrive ? "warning" : "unknown",
    failingDrive ? "At least one disk has a critical result" : smartPass ? "The last check found no issues"
      : warningDrive ? "Review the drive health results above" : "Fresh complete SMART readings are unavailable");
  const temperatures = (smart?.drives || []).filter(drive => Number.isFinite(drive.temperature_c));
  check("Drive temperatures", fresh(smart?.at) && smartPass && temperatures.length === smart.drives.length ? "pass" : "unknown",
    temperatures.length ? temperatures.map(drive => `${drive.name} ${drive.temperature_c}°C`).join(", ")
      : "Individual temperatures are unavailable in this snapshot", smart?.at);
  check("Scheduled sync and scrub", fresh(sync) && fresh(scrub, 8 * 24) ? "pass" : sync || scrub ? "warning" : "unknown",
    "Dashboard checks daily sync and weekly scrub recency. See job timestamps above");
  check("Maintenance hold", held ? "fail" : "unknown",
    held ? "Review the reason and OMV recovery instructions before retrying" : "No independently verified integrity hold status");
}

const snapraidHistoryOutcomes = {
  repaired: ["Automatic repair verified", "good"],
  resolved: ["Cleared by operator", "good"],
  reread: ["Diagnostic reread cleared errors", "warn"],
  assessing: ["Assessing errors", "note"],
  fix_reserved: ["Fix reserved · outcome unconfirmed", "warn"],
  verifying: ["Verification pending", "warn"],
  unverified: ["Repair verification failed", "bad"],
  fix_failed: ["Automatic fix failed", "bad"],
  skipped: ["Automatic repair skipped", "warn"],
};

function renderSnapraidHistory(history) {
  const available = Array.isArray(history);
  const items = available ? history : [];
  const pageCount = Math.max(1, Math.ceil(items.length / SNAPRAID_HISTORY_PAGE_SIZE));
  snapraidHistoryPage = Math.max(0, Math.min(snapraidHistoryPage, pageCount - 1));
  const first = snapraidHistoryPage * SNAPRAID_HISTORY_PAGE_SIZE;
  const rows = items.slice(first, first + SNAPRAID_HISTORY_PAGE_SIZE);
  const key = JSON.stringify([available, snapraidHistoryPage, items.length, rows]);
  if (key === snapraidHistoryRenderKey) return;
  snapraidHistoryRenderKey = key;
  const list = $("snapraid-history-rows");
  const expanded = new Set([...list.querySelectorAll("details[open]")].map(row => row.dataset.incident));
  list.replaceChildren();
  const date = at => {
    const time = stamp(at);
    time.textContent = time.title;
    return time;
  };
  for (const incident of rows) {
    const [outcome, tone] = snapraidHistoryOutcomes[incident.outcome] || ["Outcome unavailable", "note"];
    const item = node("li", undefined, "snapraid-history-item");
    const details = node("details", undefined, "issue-card");
    details.dataset.incident = incident.id;
    details.open = expanded.has(incident.id);
    const summary = node("summary", undefined, "issue-summary snapraid-history-summary");
    const drive = incident.role || "Drive unknown";
    const marked = Number.isSafeInteger(incident.bad_positions)
      ? `${incident.bad_positions} bad ${incident.bad_positions === 1 ? "position" : "positions"}` : "Bad-position count unavailable";
    const found = node("span", "Found ", "note");
    found.append(date(incident.at));
    summary.append(node("strong", drive), node("span", marked), stateText(outcome, tone), found);
    const fields = node("dl", undefined, "issue-fields");
    const add = (label, value) => {
      const field = node("dd");
      field.append(value);
      fields.append(node("dt", label), field);
    };
    const errorCounts = prefix => [["data", "data"], ["io", "I/O"], ["file", "file"]]
      .filter(([key]) => Number.isSafeInteger(incident[prefix + key]))
      .map(([key, label]) => `${incident[prefix + key]} ${label}`).join(", ");
    add("Detected", errorCounts("") || "Detailed scrub counts unavailable");
    for (const [key, label] of [["unrecoverable", "Unrecoverable errors"], ["recovered", "Positions reported recovered"], ["remaining", "Remaining bad positions"]]) {
      if (Number.isSafeInteger(incident[key])) add(label, String(incident[key]));
    }
    const verification = errorCounts("verify_");
    if (verification) add("Verification scrub", verification);
    if (incident.outcome === "repaired") add("Repair verified", Number.isFinite(incident.fixed_at) ? date(incident.fixed_at) : "Time unavailable");
    if (incident.outcome === "resolved") add("Hold cleared", Number.isFinite(incident.resolved_at) ? date(incident.resolved_at) : "Time unavailable");
    details.append(summary, fields);
    item.append(details);
    list.append(item);
  }
  const empty = $("snapraid-history-empty");
  empty.hidden = items.length > 0;
  empty.textContent = available ? "No SnapRAID errors recorded." : "OMV error history unavailable.";
  $("snapraid-history-nav").hidden = items.length === 0;
  $("snapraid-history-previous").disabled = snapraidHistoryPage === 0;
  $("snapraid-history-next").disabled = snapraidHistoryPage === pageCount - 1;
  $("snapraid-history-page").textContent = items.length
    ? `Page ${snapraidHistoryPage + 1} of ${pageCount} · ${first + 1}–${first + rows.length} of ${items.length} incidents` : "";
}

// SnapRAID fields are cached on OMV and validated by the restricted host agent.
// No refresh or rendering path issues hardware queries or maintenance commands.
function renderSnapraid(maintenance, now) {
  const data = maintenance?.snapraid;
  renderSnapraidHistory(data?.integrity_history);
  renderMaintenanceControl(maintenance);
  renderRecoveryReadiness(maintenance, now);
  const metrics = $("snapraid-metrics"), drives = $("snapraid-drives");
  metrics.replaceChildren(); drives.replaceChildren();
  $("snapraid-state").className = "note";
  $("snapraid-smart").textContent = "";
  if (!data) {
    $("snapraid-state").textContent = "Unavailable";
    $("snapraid-observed").textContent = "Waiting for cached OMV results. Upgrade both host helpers; results appear after the next maintenance observation.";
    return;
  }
  const stale = !Number.isFinite(data.updated_at) || now - data.updated_at > 180 || data.updated_at > now + 60;
  const running = Object.entries(data.current_jobs || {}).find(([, phase]) => phase === "running");
  $("snapraid-state").textContent = stale ? "Last-known status · stale" : running ? `Running ${running[0]}` : "Last scheduled observations";
  $("snapraid-state").className = stale ? "warn" : "note";
  if (data.failure_reason && data.control?.phase !== "complete") {
    $("snapraid-state").textContent = "Maintenance held: " + data.failure_reason;
    $("snapraid-state").className = "warn";
  }
  if (data.control?.phase === "complete") $("snapraid-state").textContent = "Maintenance cancelled · applications restored";
  else if (maintenance?.active && data.control?.result === "refused") $("snapraid-state").textContent = "Cancellation held · review safety checks";
  else if (["checking", "restoring"].includes(data.control?.phase)) $("snapraid-state").textContent = "Cancelling maintenance · safety checks and restoration in progress";
  $("snapraid-observed").replaceChildren(document.createTextNode("Status published "), stamp(data.updated_at),
    document.createTextNode(" · historical results and samples retain their own observation times."));
  function metric(label, value, at) {
    const item = node("div", undefined, "backup-metric");
    item.append(node("dt", label), node("dd", value));
    if (Number.isFinite(at)) {
      const observed = node("p", undefined, "note");
      observed.append(document.createTextNode("Observed "), stamp(at)); item.append(observed);
    }
    metrics.append(item);
    return item;
  }
  for (const job of ["sync", "scrub"]) {
    const result = data.jobs?.[job];
    const label = result?.status === "complete" ? "Successful" : result?.status === "cancelled" ? "Cancelled" : "Failed";
    const value = result ? label + (Number.isFinite(result.seconds) ? " · " + backupDuration(result.seconds) : "") : "No recorded result";
    const cell = metric(`Last SnapRAID ${job}`, value, result?.at);
    if (result?.status !== "complete" && Number.isFinite(data.last_success?.[job])) {
      const earlier = node("p", "Last successful ", "note");
      earlier.append(stamp(data.last_success[job]));
      cell.append(earlier);
    }
  }
  if (data.last_cancellation) metric("Last cancelled session", data.last_cancellation.date, data.last_cancellation.at);
  const counts = data.scan?.counts;
  const scanRows = counts ? Object.entries(counts).filter(([key, value]) => key !== "equal" && Number.isFinite(value) && value > 0) : [];
  const scan = metric("Last pre-sync scan", counts ? "No changes recorded" : "Unavailable", data.scan?.at);
  if (scanRows.length) {
    const values = scan.querySelector("dd"); values.replaceChildren();
    for (const [key, value] of scanRows)
      values.append(node("div", `${key[0].toUpperCase() + key.slice(1)}: ${value}`));
  }

  const smart = data.smart;
  if (!smart) {
    $("snapraid-smart").textContent = "No scheduled array SMART result recorded yet.";
    return;
  }
  $("snapraid-smart").replaceChildren(document.createTextNode(`Last scheduled SMART check${smart.complete ? "" : " · incomplete; health is unverified"}: `), stamp(smart.at));
  for (const drive of smart.drives || []) {
    const status = ["good", "warning", "bad"].includes(drive.status) ? drive.status : "unknown";
    drives.append(smartDriveTile(drive.name, status));
  }
  if (!drives.children.length) empty(drives, "Drive inventory unavailable from the last SMART check.");
}

function smartDriveTile(name, status) {
  const tile = node("article", undefined, "snapraid-drive " + status);
  const label = node("strong", name); label.title = name;
  tile.append(label, node("span", status[0].toUpperCase() + status.slice(1)));
  return tile;
}

function renderUsbSmartTile(backup) {
  const smart = usbSmartObservation(backup);
  $("snapraid-drives").append(smartDriveTile("USB", smart.status));
  if (Number.isFinite(smart.at) && smart.at > 0)
    $("snapraid-smart").append(document.createTextNode(" · Last USB SMART check: "), stamp(smart.at));
}

// Classify the newest cached measurement, never a power observation or fresh probe.
// A newer failed/unavailable reading must not fall back to an older green result.
function usbSmartObservation(backup) {
  const reports = [backup?.progress, backup?.last_health, backup?.last_run, backup?.last_success, backup?.last_verify]
    .filter(report => report?.health?.final?.status)
    .map(report => ({report, at: Math.max(...[report.updated_at, report.finished_at,
      ...(report.health.temperature_history || []).map(sample => sample.at)].filter(Number.isFinite), 0)}))
    .sort((a, b) => b.at - a.at);
  if (!reports.length) return {status: "unknown"};
  const {report, at} = reports[0], health = report.health, sample = health.final;
  let status = "unknown";
  if (sample.status === "failed" || (sample.status === "passed" && (health.failed || sample.pending > 0 || sample.uncorrectable > 0))) status = "bad";
  else if (sample.status === "passed") {
    const counters = ["pending", "uncorrectable", "reallocated", "crc", "timeout_3", "hardware_resets", "command_resets"];
    status = counters.some(key => Number.isFinite(sample[key]) && sample[key] > 0)
      || (Number.isFinite(sample.temperature_c) && sample.temperature_c >= (backup.temperature_warn_c ?? 45)) ? "warning" : "good";
  }
  return {status, at};
}

function renderUsbTiles(backup, now) {
  const drives = $("usb-smart-drives");
  const power = backup?.power_management || {};
  function reading(field, timeField) {
    const valid = value => field === "mounted" ? typeof value === "boolean" : ["active", "idle", "standby"].includes(value);
    const known = power.last_known || {};
    let candidate = valid(known[field]) ? {value: known[field], at: known[timeField] || 0} : null;
    const confirmed = valid(power[field]) && (power.connected === true || (field === "mounted" && power[field] === false));
    if (valid(power[field])) {
      const at = confirmed && Number.isFinite(power.observed_at) ? power.observed_at : 0;
      if (!candidate || at > candidate.at) candidate = {value: power[field], at};
    }
    if (candidate && (!lastUsbDisplay[field] || candidate.at >= lastUsbDisplay[field].at)) lastUsbDisplay[field] = candidate;
    const cached = lastUsbDisplay[field];
    return {value: cached?.value, at: cached?.at,
      stale: !cached || !confirmed || power[field] !== cached.value || !cached.at || now - cached.at > 150 || cached.at > now + 30};
  }
  const powerReading = reading("power_state", "power_observed_at");
  const mountReading = reading("mounted", "mount_observed_at");
  const mode = ["active", "idle"].includes(powerReading.value) ? "Active" : powerReading.value === "standby" ? "Standby" : "Waiting";
  const mount = typeof mountReading.value === "boolean" ? mountReading.value ? "Mounted" : "Unmounted" : "Waiting";
  const expectedWake = ["running", "paused"].includes(backup?.progress?.status || backup?.status);
  function tile(label, value, status, stale = false, at = null) {
    const item = node("article", undefined, "snapraid-drive " + status + (stale ? " has-stale-reading" : ""));
    const title = node("strong", label); title.title = label;
    const state = node("span", value); state.title = value;
    item.append(title, state);
    if (stale) {
      const indicator = node("span", "!", "live-stale-indicator");
      indicator.setAttribute("role", "img");
      indicator.tabIndex = 0;
      indicator.setAttribute("aria-label", at > 0 ? "Cached reading from " + fullTimestamp(new Date(at * 1000)) + "; current state not confirmed" : "Waiting for the first successful live reading");
      indicator.title = at > 0 ? "Last successful reading: " + fullTimestamp(new Date(at * 1000)) : "Waiting for the first successful live reading";
      item.append(indicator);
    }
    return item;
  }
  drives.replaceChildren(
    tile("USB power", mode, mode === "Active" ? (backup?.idle_watch_enabled && !expectedWake ? "warning" : "good")
      : mode === "Standby" ? "info" : "unknown", powerReading.stale, powerReading.at),
    tile("USB mount", mount, mount === "Mounted" ? "good" : mount === "Unmounted" ? "info" : "unknown", mountReading.stale, mountReading.at));
  const fresh = !powerReading.stale && !mountReading.stale;
  const summary = $("usb-power-summary");
  summary.replaceChildren(document.createTextNode((backup?.idle_watch_enabled
    ? "OMV checks every minute and returns an idle, unmounted USB drive to standby."
    : "Power is checked without waking the USB drive while the dashboard is visible.") + " " +
    (fresh ? "Latest check is current." : "Waiting for a current observation; displayed values may be stale.")));
  if (powerReading.at > 0 && powerReading.at === mountReading.at)
    summary.append(document.createTextNode(" Power / mount observed: "), stamp(powerReading.at), document.createTextNode("."));
  else {
    if (powerReading.at > 0) summary.append(document.createTextNode(" USB power observed: "), stamp(powerReading.at), document.createTextNode("."));
    if (mountReading.at > 0) summary.append(document.createTextNode(" USB mount observed: "), stamp(mountReading.at), document.createTextNode("."));
  }
}

function renderUsbWakeHistory(backup) {
  const panel = $("usb-wake-history"), rows = $("usb-wake-events");
  rows.replaceChildren();
  panel.hidden = backup?.idle_watch_enabled !== true;
  if (panel.hidden) return;
  const outcomes = {
    observed: "Awake outside a backup",
    maintenance_busy: "Standby deferred while maintenance owns the locks",
    mounted: "Standby withheld because the drive is mounted",
    storage_busy: "Standby withheld because the drive is in use",
    standby_requested: "Standby requested",
    standby_verified: "Standby verified",
    standby_unverified: "Standby could not be verified",
    safety_unverified: "Safety checks withheld standby",
  };
  for (const event of (backup.idle_watch_events || []).slice().reverse()) {
    const row = node("li");
    const evidence = event.holders.length ? "Observed holders: " + event.holders.join(", ") + ". " : "";
    const io = event.io_activity === true ? "Block I/O observed. " : "";
    row.append(stamp(event.at), document.createTextNode(
      " · " + (outcomes[event.result] || "Outcome unavailable") + ". " + evidence + io + "Wake cause unconfirmed."));
    rows.append(row);
  }
  if (!rows.children.length) rows.append(node("li", "No awake episodes recorded outside backup jobs."));
}

function renderBackupPreview(backup) {
  // Examples live only in this separate disclosure, never in telemetry/history.
  const preview = $("backup-preview");
  const hasReport = [backup?.last_run, backup?.last_success, backup?.last_verify].some(report => report &&
    (Number.isFinite(report.elapsed_seconds) || report.counts || report.status));
  if (preview.dataset.initialized !== "yes") {
    preview.open = !hasReport;
    if (backup) preview.dataset.initialized = "yes";
  }
  $("backup-preview-note").textContent = hasReport ? "Your available backup results are shown above." : "No backup report is available yet. This preview shows the layout only.";
}

function renderBackup(maintenance, now) {
  const backup = maintenance?.media_backup;
  renderUsbTiles(backup, now);
  renderUsbWakeHistory(backup);
  renderBackupPreview(backup);
  const metrics = $("backup-metrics");
  for (const id of ["backup-metrics", "backup-progress", "backup-coverage", "backup-counts", "backup-temperature", "backup-health", "backup-history"])
    $(id).replaceChildren();
  $("backup-state").textContent = backup ? (backup.enabled ? backup.result || backup.progress?.status || backup.status : "Disabled") : "Status unavailable";
  if (!backup) {
    $("backup-schedule").textContent = "Waiting for OMV backup telemetry. The schedule and backup results are published separately; missing telemetry does not mean backup is disabled. Upgrade both host helpers to receive the independent status updates.";
    return;
  }
  const stale = !Number.isFinite(backup.updated_at) || now - backup.updated_at > 120;
  $("backup-state").className = backup.result === "failed" || stale ? "warn" : "good";
  $("backup-schedule").textContent = `${backup.weekday || "Thursday"} · next session ${backup.next_session || "—"} · starts after all planned SnapRAID jobs finish.` +
    (stale ? " Last-known observations; OMV status is stale." : "") +
    (backup.missed_slots?.length ? " Missed weekly sessions: " + backup.missed_slots.join(", ") + ". Run manually after review." : "");
  const progress = backup.progress || {};
  const active = maintenance.active && ["running", "paused"].includes(progress.status) && !stale;
  const reading = active ? progress : (backup.operation === "verify" ? backup.last_verify : backup.last_run) || progress;
  const health = reading.health || backup.last_health?.health || {};
  const current = health.final || {};
  function metric(container, label, value) {
    const item = node("div", undefined, "backup-metric");
    item.append(node("dt", label), node("dd", value == null ? "—" : String(value)));
    container.append(item);
  }
  const appStates = ["sonarr", "radarr", "lidarr"].filter(name => typeof backup[name + "_running"] === "boolean");
  metric(metrics, "Media apps", appStates.length ? appStates.map(name => `${name[0].toUpperCase() + name.slice(1)} ${backup[name + "_running"] ? "running" : "stopped"}`).join(" · ") : "Unverified");
  metric(metrics, "Restoration", backup.restoration_confirmed == null ? "Unverified" : backup.restoration_confirmed ? "Confirmed" : "Pending");
  const failure = backup.failure_code || backup.last_run?.failure_code;
  if (failure) metric(metrics, "Last backup failure", failure.replaceAll("_", " "));
  metric(metrics, "Elapsed USB task", backupDuration(reading.elapsed_seconds));
  metric(metrics, "Transferred", size(reading.bytes_transferred));
  metric(metrics, "Current transfer rate", Number.isFinite(reading.current_bytes_per_second) ? (reading.current_bytes_per_second / 2**20).toFixed(1) + " MiB/s" : "—");
  metric(metrics, "Average transfer rate", Number.isFinite(reading.average_bytes_per_second) ? (reading.average_bytes_per_second / 2**20).toFixed(1) + " MiB/s" : "—");
  metric(metrics, "USB available", size(reading.free_bytes));
  metric(metrics, "USB capacity", size(reading.capacity_bytes));
  const shortfall = reading.capacity_shortfall || (!active ? backup.last_run?.capacity_shortfall : null);
  if (shortfall?.remaining_files > 0 && Number.isFinite(shortfall.additional_bytes)) {
    metric(metrics, "Extra USB space needed (estimate)", size(shortfall.additional_bytes));
    metric(metrics, "Files still needing backup", shortfall.remaining_files);
    metric(metrics, "Remaining file data", size(shortfall.remaining_bytes));
    $("backup-progress").append(node("p", "Capacity estimate from the last backup inventory; includes the configured free-space reserve and temporary copy workspace. Filesystem allocation and shared extents may change the actual requirement.", "note"));
  }
  metric(metrics, "Reserve", size(reading.reserve_bytes));
  metric(metrics, "Current file", active ? progress.current_file || "Inventory / finalization" : "—");
  metric(metrics, "Current file progress", active ? size(progress.file_bytes) + " / " + size(progress.file_size) : "—");
  metric(metrics, "Files copied / planned", reading.files_planned == null ? "—" : `${reading.files_completed ?? 0} / ${reading.files_planned}`);
  if (active && Number.isFinite(reading.eta_seconds))
    metric(metrics, "Estimated remaining", backupDuration(reading.eta_seconds));
  if (Number.isFinite(reading.planned_bytes) && reading.planned_bytes > 0) {
    const bar = node("progress"); bar.max = reading.planned_bytes;
    bar.value = Math.min(reading.bytes_transferred || 0, bar.max);
    bar.setAttribute("aria-label", "Bytes transferred out of planned transfer volume");
    $("backup-progress").append(bar, node("p", `${Math.min(100, 100 * bar.value / bar.max).toFixed(0)}% of planned transfer volume copied`, "note"));
  }
  for (const [key, label] of [["movies", "Movies"], ["tv_shows", "Television"]]) {
    const value = reading.coverage?.[key];
    if (!Number.isFinite(value)) continue;
    const row = node("div");
    row.append(node("p", `${label} coverage · ${value.toFixed(1)}%`));
    if (Number.isFinite(value)) {
      const bar = node("progress"); bar.max = 100; bar.value = value;
      bar.setAttribute("aria-label", label + " backup coverage"); row.append(bar);
    }
    $("backup-coverage").append(row);
  }
  for (const [category, label] of [["movies", "Movies"], ["tv_shows", "Television"]]) {
    for (const key of ["added", "replaced", "upgraded", "unchanged", "deleted", "evicted", "skipped"])
      metric($("backup-counts"), `${label} ${key}`, reading.counts?.[key + "_" + category]);
  }
  metric($("backup-counts"), "Movies blocked by capacity", reading.counts?.blocked_movies);
  metric($("backup-counts"), "Observed space released", size(reading.counts?.reclaimed_bytes));
  const power = backup.power_management || {};
  metric(metrics, "USB power management", power.enabled == null ? "Unavailable" : power.enabled ? "Enabled" : "Disabled");
  metric(metrics, "USB device (last observed)", power.connected == null ? "Unknown" : power.connected ? "Connected" : "Disconnected");
  metric(metrics, "Standby result", power.standby_result?.replaceAll("_", " ") || "—");
  if (power.last_error) metric(metrics, "USB power issue", power.last_error.replaceAll("_", " "));
  const monthly = backup.monthly_verification || {};
  if (monthly.enabled) metric(metrics, "Verification method", monthly.full_checksums ? "SHA-256 checksums" : "Sizes and timestamps");
  if (monthly.due_date) metric(metrics, "Verification scheduled date", monthly.due_date);
  if (monthly.source_backup_slot) metric(metrics, "Verification backup date", monthly.source_backup_slot);
  if (monthly.status) metric(metrics, "Monthly verification result", `${monthly.verification_month || ""} · ${monthly.status}`);
  if (active && progress.activity === "verify") metric(metrics, "Current activity", "Verifying backup files");
  const cells = $("backup-health");
  metric(cells, active ? "USB SMART" : "USB SMART (last measurement)", health.failed ? "Failure · inspect OMV report" : current.status || "Unavailable");
  metric(cells, active ? "Current temperature" : "Historical measured temperature", current.temperature_c == null ? "—" : current.temperature_c + "°C");
  metric(cells, "Peak temperature", health.max_temperature_c == null ? "—" : health.max_temperature_c + "°C");
  metric(cells, "Samples / thermal pauses", `${health.samples ?? "—"} / ${health.pause_count ?? "—"}`);
  metric(cells, "Thermal pause time", backupDuration(health.pause_seconds));
  for (const [key, label] of [["timeout_3", "Command timeouts"], ["hardware_resets", "Hardware resets"], ["command_resets", "Command-interrupting resets"], ["pending", "Pending sectors"], ["reallocated", "Reallocated sectors"], ["uncorrectable", "Uncorrectable sectors"], ["crc", "Interface CRC errors"]])
    metric(cells, label, current[key]);
  const samples = (health.temperature_history || []).filter(s => Number.isFinite(s.temperature_c));
  if (samples.length > 1) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 640 180"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "USB temperature history; samples from " + samples[0].temperature_c + " to " + samples.at(-1).temperature_c + " degrees Celsius");
    const low = Math.min(30, ...samples.map(s => s.temperature_c)), high = Math.max(65, ...samples.map(s => s.temperature_c));
    const y = temp => 150 - (temp-low)/(high-low)*130;
    for (const [temp, cls] of [[backup.temperature_warn_c ?? 45, "temperature-warn"], [backup.temperature_pause_c ?? 55, "temperature-pause"]]) {
      const line = document.createElementNS(svg.namespaceURI, "line");
      for (const [key, value] of Object.entries({x1: 20, x2: 620, y1: y(temp), y2: y(temp)})) line.setAttribute(key, value);
      line.setAttribute("class", cls); svg.append(line);
      const label = document.createElementNS(svg.namespaceURI, "text"); label.setAttribute("x", 22); label.setAttribute("y", y(temp)-4); label.textContent = temp + "°C"; svg.append(label);
    }
    const line = document.createElementNS(svg.namespaceURI, "polyline");
    line.setAttribute("points", samples.map((s, i) => `${20+i/(samples.length-1)*600},${y(s.temperature_c)}`).join(" "));
    line.setAttribute("class", "temperature-line"); svg.append(line);
    for (const [entry, x, anchor] of [[samples[0], 20, "start"], [samples.at(-1), 620, "end"]]) {
      const label = document.createElementNS(svg.namespaceURI, "text");
      label.setAttribute("x", x); label.setAttribute("y", 174); label.setAttribute("text-anchor", anchor);
      label.textContent = timeFormat.format(new Date(entry.at*1000)); svg.append(label);
    }
    $("backup-temperature").append(node("h3", "USB temperature history"), svg);
  } else empty($("backup-temperature"), "Temperature history appears after multiple observations.");
  metric(cells, "Last successful SMART temperature", power.last_temperature_c == null ? "—" : power.last_temperature_c + "°C (historical)");
  metric(cells, "Last backup peak temperature", power.last_backup_peak_c == null ? "—" : power.last_backup_peak_c + "°C");
  for (const [label, at] of [["Last verified standby", power.last_standby_at], ["Last successful wake", power.last_wake_at], ["Last successful SMART measurement", power.last_smart_at]]) {
    const item = node("p", label + ": ");
    if (Number.isFinite(at)) item.append(stamp(at)); else item.append(document.createTextNode("—"));
    $("backup-history").append(item);
  }
  for (const [label, report] of [["Last backup attempt", backup.last_run], ["Last backup success", backup.last_success], ["Last verification", backup.last_verify], ["Independent USB health", backup.last_health]]) {
    if (report?.finished_at && label === "Last backup attempt" && report.finished_at === backup.last_success?.finished_at) continue;
    const item = node("p", label + ": ");
    if (report?.finished_at) item.append(stamp(report.finished_at)); else item.append(document.createTextNode("—"));
    $("backup-history").append(item);
  }
}

function renderMetrics(history) {
  const counts = history?.available ? history.windows[hours] : null;
  $("metrics").replaceChildren(
    ...[
      ["Cleaned", "cleaned", "good"],
      ["Rejection candidates", "rejected", "warn"],
      ["Warnings", "warnings", "warn"],
      ["Errors", "errors", "bad"],
    ].map(([label, key, color]) => {
      const metric = node("div", undefined, "metric");
      metric.append(
        node("span", label),
        node(
          "strong",
          counts ? String(counts[key]) : "—",
          counts?.[key] ? color : "",
        ),
      );
      return metric;
    }),
  );
  $("coverage").textContent = !counts
    ? `History unavailable${history?.detail ? ": " + history.detail : "; waiting for first collection."}`
    : `${counts.partial ? "Partial window · " : ""}Recorded since ${fullTimestamp(new Date(history.since * 1000))}. Event counts overlap; candidates include dry run. Downtime is not observed.${history.gap ? " Recording failures may leave gaps." : ""}`;
}
function renderRemovalRules(reference) {
  // Policy comes from the daemon's runtime constants. Browser reads only display
  // it; neither expanding this panel nor refreshing can initiate deletion.
  const body = $("removal-rule-rows");
  body.replaceChildren();
  for (const rule of reference?.rows || []) {
    const row = node("tr");
    row.append(node("td", rule.condition), node("td", rule.action));
    body.append(row);
  }
  $("removal-rule-notes").replaceChildren(
    ...(reference?.notes || []).map((note) => node("li", note)),
  );
  if (!reference)
    $("removal-rule-notes").append(node("li", "Download Removal Rules will appear after the next successful status response."));
}

function recentDownloads(history, now = Date.now() / 1000) {
  // Refilter cached observations so an old page cannot retain expired rows.
  return (history?.activity || []).filter(item => Number.isFinite(item.at) &&
    item.at >= now - ACTIVITY_WINDOW_SECONDS && item.at <= now).slice(0, ACTIVITY_LIMIT);
}

function renderRecentDownloads(history) {
  // Navigation only slices the bounded cached history. It never polls services.
  const items = recentDownloads(history);
  const pageCount = Math.max(1, Math.ceil(items.length / ACTIVITY_PAGE_SIZE));
  activityPage = Math.max(0, Math.min(activityPage, pageCount - 1));
  $("activity").replaceChildren();
  for (const item of items.slice(activityPage * ACTIVITY_PAGE_SIZE, (activityPage + 1) * ACTIVITY_PAGE_SIZE)) {
    const row = node("tr");
    const name = node("td");
    const details = node("details");
    details.append(node("summary", item.name), node("p", item.detail));
    name.append(details);
    const decision = node("td");
    decision.append(stateText(item.decision, decisionColor(item.decision)));
    const at = node("td");
    at.append(stamp(item.at));
    row.append(name, decision, at);
    $("activity").append(row);
  }
  if (!$("activity").children.length) {
    const row = node("tr");
    const cell = node("td", history?.available ? "No download decisions recorded in the last 30 days." : "Recent download history is unavailable.", "empty");
    cell.colSpan = 3;
    row.append(cell);
    $("activity").append(row);
  }
  $("activity-first").disabled = $("activity-backward").disabled = activityPage === 0;
  $("activity-forward").disabled = $("activity-last").disabled = activityPage === pageCount - 1;
  const first = items.length ? activityPage * ACTIVITY_PAGE_SIZE + 1 : 0;
  const last = Math.min((activityPage + 1) * ACTIVITY_PAGE_SIZE, items.length);
  $("activity-page").textContent = history?.available
    ? `Page ${activityPage + 1} of ${pageCount} · ${first}–${last} of ${items.length} entries`
    : "Recent history unavailable";
}

function recentIssues(history) {
  const now = Date.now() / 1000;
  return (history?.issues || []).filter((issue) => Number.isFinite(issue.at) && issue.at >= now - 24 * 3600 && issue.at <= now);
}

function renderIssues(history) {
  const items = recentIssues(history);
  const pages = Math.max(1, Math.ceil(items.length / ISSUE_PAGE_SIZE));
  issuesPage = Math.max(0, Math.min(issuesPage, pages - 1));
  const retainedKeys = new Set(items.map(issue => JSON.stringify([issue.level, issue.message])));
  for (const key of expandedIssues) if (!retainedKeys.has(key)) expandedIssues.delete(key);
  $("issues").replaceChildren();
  for (const issue of items.slice(issuesPage * ISSUE_PAGE_SIZE, (issuesPage + 1) * ISSUE_PAGE_SIZE)) {
    const key = JSON.stringify([issue.level, issue.message]);
    const event = node("details", undefined, "event issue-card");
    event.open = expandedIssues.has(key);
    event.addEventListener("toggle", () => {
      if (!event.isConnected) return;
      if (event.open) expandedIssues.add(key); else expandedIssues.delete(key);
    });
    const summary = node("summary", undefined, "issue-summary");
    const head = node("div", undefined, "event-head");
    head.append(stateText(issue.level, issue.level === "WARNING" ? "warn" : "bad"), stamp(issue.at));
    summary.append(head, node("h3", issue.title || "Operation needs attention", "issue-title"));
    event.append(summary);
    const fields = node("dl", undefined, "issue-fields");
    for (const [label, value, color] of [
      ["Type", issue.category, "issue-category"], ["Download", issue.download, "issue-filename"],
      ["File", issue.filename, "issue-filename"], ["Reason", issue.reason || issue.message, "issue-reason"],
      ["Next step", issue.action, "issue-action"], ["Recovery ID", issue.recovery, "issue-recovery"],
      ["Retry", issue.retry_seconds == null ? null : `${duration(issue.retry_seconds)}${issue.attempt == null ? "" : " · attempt " + issue.attempt}`, "issue-retry"],
      ["Repeated", issue.occurrences > 1 ? `${issue.occurrences} times · first seen ${fullTimestamp(new Date(issue.first_at * 1000))}` : null, "issue-retry"],
    ]) {
      if (value) fields.append(node("dt", label), node("dd", String(value), color));
    }
    event.append(fields);
    $("issues").append(event);
  }
  if (!items.length) empty($("issues"), history?.available ? "No warnings or errors recorded in the last 24 hours." : "Warning and error history is not available yet.");
  $("issues-first").disabled = $("issues-backward").disabled = issuesPage === 0;
  $("issues-forward").disabled = $("issues-last").disabled = issuesPage === pages - 1;
  const first = items.length ? issuesPage * ISSUE_PAGE_SIZE + 1 : 0;
  const last = Math.min((issuesPage + 1) * ISSUE_PAGE_SIZE, items.length);
  const events = items.reduce((total, item) => total + (item.occurrences || 1), 0);
  $("issues-page").textContent = history?.available
    ? `Page ${issuesPage + 1} of ${pages} · ${first}–${last} of ${items.length} groups · ${events} events${pages === 1 ? " · All groups fit on this page" : ""}`
    : "Warning history unavailable";
}

function groupDrives(drives) {
  // A filesystem identity comes from the exact opened probe descriptor. Equal
  // capacities or similar paths alone never establish a shared logical medium.
  const groups = new Map();
  drives.forEach((drive, index) => {
    const known = typeof drive.filesystem_id === "string" && /^\d{1,30}$/.test(drive.filesystem_id);
    const key = known ? `filesystem:${drive.filesystem_id}` : `unknown:${index}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(drive);
  });
  return [...groups.values()];
}

function renderDrives(drives) {
  $("drives").replaceChildren();
  for (const members of groupDrives(drives)) {
    const ok = members.every(drive => drive.ok === true);
    const roles = [...new Set(members.map(drive => drive.name === "State" ? "State" : "Downloads"))];
    const title = members.length > 1 ? roles.join(" & ") : members[0].name;
    const section = node("article", undefined, "drive");
    const head = node("div", undefined, "drive-head");
    head.append(node("span", title), node("strong", ok ? "Checks verified" : "Check failed", ok ? "good" : "bad"));
    section.append(head);
    if (members.length > 1) {
      const failed = members.filter(drive => !drive.ok).length;
      section.append(node("p", `${members.length} folder checks on the same logical medium${failed ? ` · ${failed} failed` : ""}`, "note"));
      const details = node("details");
      details.append(node("summary", "Folder access checks"));
      for (const drive of members) {
        const row = node("p", undefined, "note");
        row.append(node("strong", drive.name + (drive.ok ? " · Passed" : " · Failed"), drive.ok ? "good" : "bad"),
          node("span", `${drive.path} · ${drive.detail}`, "drive-detail"));
        details.append(row);
      }
      section.append(details);
    } else {
      section.append(node("p", `${members[0].path} · ${members[0].detail}`, "note"));
    }
    // Count capacity once, even when several scoped aliases reach this medium.
    // Quotas or intervening writes can differ: use the smallest observed values.
    const capacities = members.filter(drive => Number.isFinite(drive.total_bytes) && drive.total_bytes > 0 && Number.isFinite(drive.free_bytes));
    if (capacities.length) {
      const total = Math.min(...capacities.map(drive => drive.total_bytes));
      const free = Math.max(0, Math.min(total, ...capacities.map(drive => drive.free_bytes)));
      const label = node("div", undefined, "capacity-label");
      if (capacities.some(drive => drive.space_stale)) label.classList.add('live-reading-old');
      label.append(node("span", "Available space (observed)"), node("span", `${size(free)} free / ${size(total)}`));
      const meter = node("meter"); meter.min = 0; meter.max = total; meter.value = free;
      meter.setAttribute("aria-label", title + " available space"); section.append(label, meter);
    }
    $("drives").append(section);
  }
  if (!drives.length) empty($("drives"), "Drive checks are being collected.");
}

function renderSchedule(data) {
  const body = $("schedule-rows"); body.replaceChildren();
  const schedule = data.maintenance?.snapraid?.schedule;
  const published = data.maintenance?.snapraid?.updated_at;
  const now = data.served_at || Date.now()/1000;
  const stale = !Number.isFinite(published) || now - published > 180 || published > now + 60;
  $("schedule-state").textContent = !schedule ? "OMV schedule unavailable" : stale ? "Last-known schedule · stale" : data.maintenance?.active ? "Active session settings" : "Configured schedule";
  function row(name, value) {
    const line = node("tr"); line.append(node("th", name), node("td", value));
    line.firstChild.scope = "row"; body.append(line);
  }
  const clock = minute => `${String(Math.floor(minute/60)).padStart(2,"0")}:${String(minute%60).padStart(2,"0")}`;
  const days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  if (data.library) row("Library scan", data.library.mode === "preview" ? "Inventory only · waiting for approval on OMV" : "Sunday at 06:00 · waits for maintenance");
  if (schedule) {
    row("Maintenance hold", `Daily at ${clock(schedule.hold_minute)} · stop Sonarr/Radarr; qBittorrent continues.`);
    row("SnapRAID sync", `Daily at or after ${clock(schedule.sync_minute)} · requires successful preflight and confirmed app hold.`);
    const mode = schedule.catchup_active === true ? "Daily catch-up" : schedule.catchup_active === false ? `Normal weekly · ${days[schedule.scrub_weekday]}` : "Mode unavailable";
    row("SnapRAID scrub", `${mode}${schedule.coverage_problem ? " · latest coverage unavailable; saved mode retained" : ""}. After successful sync; adding catch-up work requires fresh healthy coverage. Weekly baseline ${days[schedule.scrub_weekday]}. Catch-up starts above ${schedule.catchup_start}% unscrubbed and ends at ${schedule.catchup_stop}% or less.`);
    row("Weekly USB media backup", schedule.backup_enabled ? `${days[schedule.backup_weekday]} · after all planned SnapRAID jobs and required health checks; no fixed start time.` : "Disabled");
    const verificationTiming = schedule.monthly_after_backup === false ? `${days[schedule.monthly_weekday]} after the first successful ${days[schedule.backup_weekday]} backup each month · after that day's SnapRAID jobs; compares the saved backup inventory. Failed/missed backups wait for the next successful scheduled backup.` : `After the first ${days[schedule.backup_weekday]} backup each month · no separate fixed time.`;
    row("Monthly USB verification", schedule.backup_enabled && schedule.monthly_enabled ? verificationTiming : "Disabled");
    row("USB SMART check", schedule.backup_enabled && schedule.daily_health_enabled ? `Daily at ${clock(schedule.daily_health_minute)} · ${schedule.daily_health_allow_wake ? "may wake USB under configured policy" : "non-waking; standby readings preserve historical measurements"}.` : "Disabled");
    row("USB power / mount status", data.maintenance?.media_backup?.idle_watch_enabled
      ? "Every minute, including when the dashboard is closed. Standby requires an idle, unmounted drive."
      : "Every minute while a dashboard tab is visible. Non-waking power and mount checks.");
    row("USB power cycle", schedule.backup_enabled && schedule.power_enabled ? `Backup and scheduled verification sessions · wake and mount after sync/scrub, immediately before USB work; unmount and request standby after that task finishes. Up to ${schedule.standby_max_attempts} standby requests, checked ${schedule.standby_verify_seconds} seconds after each.` : "Managed USB power disabled");
    row("App restoration", "After all planned work and required production health checks; restore only the original Sonarr/Radarr states. Media Manager resumes after the app startup grace. No fixed time.");
    row("Array SMART check", "After planned SnapRAID jobs and before app restoration; also after a script exits unsuccessfully.");
    row("Array accessibility monitor", `Every ${schedule.array_watch_seconds} seconds · independent of maintenance.`);
    row("Maintenance coordinator", `Every ${schedule.coordinator_seconds} seconds · new sessions start only between ${clock(schedule.hold_minute)} and ${clock(schedule.start_cutoff_minute)}; active sessions may overrun.`);
  } else row("OMV tasks", "Waiting for the host helpers to publish configured schedules; no schedule is inferred from missing observations.");
  const settings = data.settings;
  if (settings) {
    row("Download polling", `Every ${settings.poll_seconds} seconds`);
    if (Number.isFinite(settings.import_check_seconds)) row("Arr import rechecks", `Every ${settings.import_check_seconds} seconds after initial validation`);
    if (Number.isFinite(settings.diagnostic_refresh_seconds)) row("Dashboard diagnostics", `${settings.diagnostic_refresh_seconds} seconds after the previous collection finishes`);
  }
  row("Dashboard refresh", "Every 10 seconds · cached status only");
}

function renderLibrary(library, now) {
  const metrics = $("library-metrics"), counts = $("library-counts");
  metrics.replaceChildren();
  counts.replaceChildren();
  $("library-details").hidden = !library;
  const state = $("library-state"), observed = $("library-observed");
  if (!library) {
    state.textContent = "Awaiting inventory";
    observed.textContent = "No library report available.";
    return;
  }
  const preview = library.mode === "preview";
  const stale = now - library.updated > 8 * 86400 || library.updated > now + 60;
  state.textContent = (preview ? "Inventory only" : "Automatic cleanup") + (stale ? " · stale" : "");
  observed.replaceChildren("Last scan ", stamp(library.updated), preview ? " · Review on OMV before enabling changes." : " · Seven-day minimum quarantine.");
  function field(container, label, value) {
    const item = node("div", undefined, "backup-metric");
    item.append(node("dt", label), node("dd", value ?? "—"));
    container.append(item);
  }
  for (const [label, key] of [["Movies", "movies"], ["Series", "tv_series"], ["Episodes", "tv_episodes"],
    ["For review", "review"], ["Pending repairs", "repairs"]]) field(metrics, label, library[key]?.toLocaleString());
  field(metrics, "Video size", size(library.bytes));
  for (const [label, key] of [["Files", "media_files"], ["Seasons", "tv_seasons"], ["Subtitles", "subtitles"],
    ["Missing movies", "missing_movies"], ["Missing seasons", "missing_seasons"], ["Missing episodes", "missing_episodes"],
    ["Playback checks", "checked"], ["Damaged videos", "damaged"], ["Duplicates", "duplicate"], ["Duplicate seasons", "duplicate_seasons"],
    ["Empty folders", "empty"], ["Empty folders removed", "pruned"], ["Video extras", "extra"], ["Supporting files", "sidecar"], ["Proposed registrations", "registrations"],
    ["Registered", "registered"], ["Moved to quarantine", "moved"], ["Deferred", "deferred"],
    ["Interrupted captures", "interrupted"], ["Failed or uncertain repairs", "failed"]]) field(counts, label, library[key]?.toLocaleString());
  field(counts, "Quarantine size", size(library.quarantined));
  field(counts, "Released (estimate)", size(library.released));
  field(counts, "Elapsed", backupDuration(library.elapsed));
}

function render(data) {
  renderLibrary(data.library, data.served_at || Date.now()/1000);
  current = data;
  renderSchedule(data);
  renderSnapraid(data.maintenance, data.served_at || Date.now()/1000);
  renderUsbSmartTile(data.maintenance?.media_backup);
  renderRemovalRules(data.removal_rules);
  renderBackup(data.maintenance, data.served_at || Date.now()/1000);
  $("version").textContent = data.version ? "v" + data.version : "—";
  renderArrayFreeSpace(data);
  const cacheAge = data.cache_age_seconds;
  $("updated").textContent =
    cacheAge == null
      ? "First collection running…"
      : `Checked ${duration(cacheAge)} ago`;
  const notices = [];
  const monitor = data.usb_monitor;
  if (!document.hidden && monitor?.viewer_required) {
    if (monitor.transport !== 'status_headers' || !monitor.viewer_accepted)
      notices.push('Live monitoring cannot detect this visible dashboard. Check that the proxy forwards the Media Manager viewer headers and upgrade the app.');
    else if (monitor.signal_error)
      notices.push('Live monitoring cannot save viewer demand. Check the app state-directory permissions. Cached readings remain visible; retrying automatically.');
  }

  if (data.maintenance?.active)
    notices.push("Maintenance: " + data.maintenance.detail + ". Torrent processing is suspended; qBittorrent can continue downloading.");
  if (!data.ready)
    notices.push(
      "Collecting the first status snapshot. Torrent polling continues independently.",
    );
  else if (data.stale)
    notices.push(
      "Diagnostics are stale. Connection and drive details below are the last observed results.",
    );
  if (data.collection_error) notices.push(data.collection_error);
  $("notice").hidden = notices.length === 0;
  $("notice").textContent = notices.join(" ");
  $("poll-health").replaceChildren(
    stateText(
      data.maintenance?.active ? "Maintenance active" : data.poll?.healthy ? "Polling active" : "Polling not current",
      data.poll?.healthy ? "good" : "warn",
    ),
  );
  $("mode").textContent = data.settings
    ? data.settings.dry_run
      ? "Dry-run mode"
      : "Live mode"
    : "Mode —";
  $("mode").className = data.settings?.dry_run ? "dry" : "";
  $("last-poll").textContent =
    `Last poll: ${data.poll?.age_seconds == null ? "unavailable" : duration(data.poll.age_seconds) + " ago"}`;
  $("uptime").textContent =
    "Uptime: " +
    (data.history?.started
      ? duration(data.served_at - data.history.started)
      : "—");
  const services =
    data.services ||
    ["qBittorrent", "Sonarr", "Radarr", "Lidarr"].map((name) => ({
      name,
      ok: null,
      detail: "Waiting for collection",
    }));
  if (data.maintenance?.active) {
    for (const service of services) {
      if (["Sonarr", "Radarr", "Lidarr"].includes(service.name)) {
        service.ok = null;
        service.detail = "Maintenance: intentionally unavailable";
      }
    }
  }
  const drives = data.drives || [];
  const storageOK = drives.length > 0 && drives.every((drive) => drive.ok);
  const items = [
    ...services,
    {
      name: "Storage",
      ok: drives.length ? storageOK : null,
      detail: drives.length
        ? `${drives.filter((d) => d.ok).length} of ${drives.length} paths checked`
        : "Waiting for collection",
    },
  ];
  $("services").replaceChildren(
    ...items.map((service) => {
      const box = node("article", undefined, "service");
      const status =
        service.ok === true
          ? service.name === "Storage"
            ? "Accessible"
            : "Connected"
          : service.ok === false
            ? "Needs attention"
            : "Not checked";
      const heading = node("p", undefined, "service-state");
      heading.append(
        stateText(
          status,
          service.ok === true ? "good" : service.ok === false ? "bad" : "warn",
        ),
      );
      box.append(
        node("h3", service.name),
        heading,
      );
      return box;
    }),
  );
  renderMetrics(data.history);
  renderRecentDownloads(data.history);
  const snapshot = data.history?.snapshot;
  const persisted = data.journal?.available ? data.journal.counts : {};
  const observed = snapshot?.counts || {};
  const counters = [
    ["Pending deletions", persisted.pending],
    ["Awaiting import", observed.waiting_for_import],
    ["Import grace", observed.import_grace],
    ["Filesystem holds", persisted.filesystem_retry],
    ["Cleanup retries", persisted.cleanup_retry],
    ["Orphan cleanup holds", persisted.orphan_failures],
    ["Metadata waits (persisted)", persisted.metadata_wait],
    ["Stalled timers (persisted)", persisted.stalled_wait],
  ];
  $("counters").replaceChildren(
    ...counters.map(([label, value]) => {
      const row = node("div");
      row.append(
        node("dt", label),
        node(
          "dd",
          value == null ? "—" : String(value),
          Number(value) > 0 ? "warn" : "good",
        ),
      );
      return row;
    }),
  );
  $("snapshot-age").textContent = snapshot
    ? `Import counts last observed ${fullTimestamp(new Date(snapshot.at * 1000))}. Counters overlap; timers are memory-only in dry run.`
    : "No completed-poll counts recorded yet. Persisted counts exclude dry-run timers.";
  const qbit = services.find((service) => service.name === "qBittorrent");
  $("torrent-states").textContent = qbit?.states
    ? "Managed states: " +
      (Object.entries(qbit.states)
        .map(([state, count]) => `${state} ${count}`)
        .join(" · ") || "none")
    : "";
  renderIssues(data.history);
  renderDrives(drives);
  const settings = data.settings;
  $("settings").textContent = settings
    ? `Poll interval ${settings.poll_seconds}s · Import grace ${settings.import_grace_minutes}m · Video validation ${settings.verify_video_content ? "enabled" : "disabled"} · Completed cleanup ${settings.cleanup_leftovers ? "enabled" : "disabled"} · Orphan cleanup ${settings.orphan_cleanup ? "enabled (15m absence)" : "disabled"} · UID:GID ${settings.uid}:${settings.gid}`
    : "";
}

async function refresh() {
  if (busy) return;
  busy = true;
  $("refresh").disabled = true;
  try {
    const response = await fetch("api/status", {
      cache: "no-store",
      headers: viewerHeaders(),
      signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error("Status request failed");
    const data = await response.json();
    if (typeof data.ready !== "boolean")
      throw new Error("Invalid status response");
    lastFetch = Date.now();
    connectionError = false;
    render(data);
  } catch {
    connectionError = true;
    $("notice").hidden = false;
    $("notice").textContent =
      "Status page connection lost. Displayed values are older observations; retrying automatically.";
    $("poll-health").replaceChildren(
      stateText("Polling status unavailable", "warn"),
    );
    $("updated").textContent = "Connection unavailable";
  } finally {
    busy = false;
    $("refresh").disabled = false;
  }
}
document.querySelectorAll("[data-hours]").forEach((button) =>
  button.addEventListener("click", () => {
    hours = button.dataset.hours;
    document
      .querySelectorAll("[data-hours]")
      .forEach((item) =>
        item.setAttribute("aria-pressed", String(item === button)),
      );
    renderMetrics(current?.history);
  }),
);
for (const [id, destination] of [
  ["activity-first", () => 0],
  ["activity-backward", () => activityPage - 1],
  ["activity-forward", () => activityPage + 1],
  ["activity-last", () => Math.max(0, Math.ceil(recentDownloads(current?.history).length / ACTIVITY_PAGE_SIZE) - 1)],
]) {
  $(id).addEventListener("click", () => {
    activityPage = destination();
    renderRecentDownloads(current?.history);
  });
}
for (const [id, offset] of [["snapraid-history-previous", -1], ["snapraid-history-next", 1]]) {
  $(id).addEventListener("click", () => {
    snapraidHistoryPage += offset;
    renderSnapraidHistory(current?.maintenance?.snapraid?.integrity_history);
  });
}
$("cancel-maintenance").addEventListener("click", () => {
  cancellationRevision = current?.maintenance?.snapraid?.control?.revision;
  if (!cancellationRevision) return;
  $("cancel-maintenance-confirm").checked = false;
  $("confirm-cancel-maintenance").disabled = true;
  $("cancel-maintenance-dialog").showModal();
  $("keep-maintenance").focus();
});
$("keep-maintenance").addEventListener("click", () => $("cancel-maintenance-dialog").close());
$("cancel-maintenance-confirm").addEventListener("change", () => {
  $("confirm-cancel-maintenance").disabled = !$("cancel-maintenance-confirm").checked;
});
$("confirm-cancel-maintenance").addEventListener("click", async () => {
  if (!$("cancel-maintenance-confirm").checked || cancellationSubmitting) return;
  cancellationSubmitting = true;
  $("cancel-maintenance-dialog").close();
  $("cancel-maintenance").disabled = true;
  try {
    const response = await fetch("/api/maintenance/cancel", {
      method: "POST", redirect: "error", credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": current?.csrf_token || ""},
      body: JSON.stringify({revision: cancellationRevision, confirm_jobs_stopped: true}),
    });
    if (response.status !== 202) {
      const text = (response.headers.get("Content-Type") || "").startsWith("text/plain")
        ? (await response.text()).slice(0, 500) : "Cancellation submission is unconfirmed; refresh status before retrying.";
      throw new Error(text);
    }
    let acknowledgement;
    try { acknowledgement = await response.json(); } catch { acknowledgement = null; }
    if (!/^[0-9a-f]{32}$/.test(acknowledgement?.request_id || ""))
      throw new Error("Cancellation submission is unconfirmed; refresh status before retrying.");
    queuedCancellationRevision = cancellationRevision;
    $("cancel-maintenance-status").textContent = "Cancellation queued. OMV will check workers and production health on its next coordinator tick. The hold remains active until restoration is confirmed.";
  } catch (error) {
    $("cancel-maintenance-status").textContent = error.message || "Cancellation submission is unconfirmed; refresh status before trying again.";
  } finally {
    cancellationSubmitting = false;
    $("cancel-maintenance").disabled = false;
  }
});
$("refresh").addEventListener("click", refresh);
for (const [id, destination] of [
  ["issues-first", () => 0], ["issues-backward", () => issuesPage - 1],
  ["issues-forward", () => issuesPage + 1],
  ["issues-last", () => Math.max(0, Math.ceil(recentIssues(current?.history).length / ISSUE_PAGE_SIZE) - 1)],
]) {
  $(id).addEventListener("click", () => { issuesPage = destination(); renderIssues(current?.history); });
}
render({ ready: false, poll: { healthy: false } });
refresh();
setInterval(() => { if (!document.hidden) void refresh(); }, 10000);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) releaseViewing();
  else void refresh();
});
window.addEventListener('pagehide', releaseViewing);
window.addEventListener('pageshow', () => { if (!document.hidden) void refresh(); });
setInterval(() => {
  if (current && lastFetch) {
    const now = (current.served_at || Date.now()/1000) + (Date.now() - lastFetch)/1000;
    renderArrayFreeSpace(current, now);
    renderUsbTiles(current.maintenance?.media_backup, now);
  }
  if (!connectionError && lastFetch && Date.now() - lastFetch > 15000) {
    $("notice").hidden = false;
    $("notice").textContent =
      "Page updates are delayed. Displayed values may be stale.";
    $("poll-health").replaceChildren(
      stateText("Polling status unavailable", "warn"),
    );
  }
}, 5000);
