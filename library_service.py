"""Weekly OMV library inventory and guarded cleanup. Never loaded by Guard."""

from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import base64
import fcntl
import hashlib
import json
import logging
import os
import re
from pathlib import Path
import subprocess
import time
import uuid

from maintenance import (
    ZONE,
    DEFAULT_STATUS,
    REMOTE_CONFIG,
    Coordinator,
    atomic_json,
    private_directory,
    root_config,
    ssh_command,
    pushover_keys,
    send_pushover,
)
from media_backup import check_sources, check_branches
from media_backup_common import BackupError
from media_backup_control import backup_lock
from media_read_admission import AdmissionError, INTENT, READERS, _lock, maintenance_priority
from snapraid_guarded import ARRAY_DIRECTORY, LOCK, GuardedError, Workflow, private_file, managed_installation
from library_arr import Arr, Index
from library_database import catalog
from library_files import (
    KINDS,
    WEEK,
    directory,
    discover,
    playback,
    opened,
    capture,
    purge,
    prune_empty,
    remove_empty,
    require,
)
from library_plan import duplicate_seasons, plan, snapshot
from library_repair import repair, targets

STATE = Path("/var/lib/media-manager-library")
CONFIG = STATE / "config.json"
CONTROL = STATE / "control.json"
JOURNAL = Path("/var/lib/torrent-guard-maintenance")
CRON = "/etc/cron.d/media-manager-library"
LEGACY_SCHEDULE = (
    "# media-manager library checks Eastern time and maintenance locks\n"
    "*/5 * * * * root /usr/local/sbin/media-maintenance library-tick\n"
)
SCHEDULE = (
    "# media-manager library checks after the minute's maintenance poll\n"
    "*/5 * * * * root /usr/bin/sleep 30 && exec /usr/local/sbin/media-maintenance library-tick\n"
)
SETUP_LOCK = Path("/run/lock/torrent-guard-setup-omv.lock")
SETUP_REASON = "Library inventory paused for OMV setup"
JOURNAL_WAIT_SECONDS = 15
WINDOW_REASON = "Reserved maintenance window (01:40 to 06:00 Eastern)"
LOG = logging.getLogger(__name__)


class Pause(RuntimeError):
    """Yield until the next eligible cron invocation."""


def clock():
    """Use the coordinator's Eastern calendar even when cron runs in UTC."""
    return datetime.now(ZONE)


def slot(now):
    """Most recent Sunday at or after 06:00, including held and interrupted runs."""
    day = now.date() - timedelta(days=(now.weekday() + 1) % 7)
    if day == now.date() and now.hour < 6:
        day -= timedelta(days=7)
    return day.isoformat()


def check_window():
    """Leave a 20-minute drain window for the daily maintenance hold."""
    now = clock()
    if 100 <= now.hour * 60 + now.minute < 360:
        raise Pause(WINDOW_REASON)


def scan_checkpoint() -> None:
    """Yield at a read boundary when setup owns its live lock, never just on file existence."""
    check_window()
    try:
        with _lock(SETUP_LOCK, fcntl.LOCK_SH, allow_sticky=True):
            pass
    except FileNotFoundError:
        # The runtime lock directory is volatile across reboots.
        return
    except BlockingIOError as error:
        raise Pause(SETUP_REASON) from error


def acquire_journal(journal, *, shared=False):
    """Give a short coordinator poll time to finish without queuing behind maintenance."""
    deadline = time.monotonic() + JOURNAL_WAIT_SECONDS
    waiting = False
    while True:
        check_window()
        if waiting and time.monotonic() >= deadline:
            raise Pause(f"Maintenance journal still busy after {JOURNAL_WAIT_SECONDS} seconds")
        try:
            fcntl.flock(journal, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if not waiting:
                progress("Waiting", reason="Maintenance journal lock is busy")
                waiting = True
            time.sleep(max(0, min(1, deadline - time.monotonic())))
    check_window()
    if waiting:
        progress("Validating OMV maintenance state")


def remote(config, verb):
    """Use the fixed, pinned SSH identity and a fresh request nonce."""
    nonce = uuid.uuid4().hex
    reply = json.loads(
        subprocess.run(
            ssh_command(config, verb + " " + nonce),
            timeout=30,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ).stdout
    )
    require(reply.get("session") == nonce and reply.get("ok") is True)
    return reply


class LibraryScan(Workflow):
    """Share the existing guards with enrolled readers until the first change phase."""

    def __init__(self):
        super().__init__(diff_timeout=600)
        self.exclusive = False

    def lock(self, path: Path) -> None:
        """Take both guards before inherited preflight and subprocess registration."""
        require(path == LOCK and not self.fds)
        # Serialize only acquisition with broker handoffs. A whole inventory is
        # not a bounded Music Manager read and must not join its drain counter.
        with _lock(ARRAY_DIRECTORY / INTENT, fcntl.LOCK_EX):
            with _lock(ARRAY_DIRECTORY / READERS, fcntl.LOCK_SH):
                self.fds.append(self.stack.enter_context(
                    _lock(LOCK, fcntl.LOCK_SH, allow_sticky=True)
                ))
                self.fds.append(self.stack.enter_context(
                    _lock(ARRAY_DIRECTORY / "media-array.lock", fcntl.LOCK_SH)
                ))
        self.audit.write("PASS shared library inventory guards")

    def writer_lock(self) -> None:
        """Drain bounded reads and take both exclusive guards before any action."""
        require(len(self.fds) == 2 and not self.exclusive)
        require(os.path.lexists(ARRAY_DIRECTORY / INTENT))
        check_window()
        try:
            with maintenance_priority(ARRAY_DIRECTORY):
                # Linux flock conversion can drop the prior lock. Keep intent,
                # the journal, USB and the other guard throughout each conversion.
                for fd in reversed(self.fds):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (AdmissionError, BlockingIOError) as error:
            raise Pause("Waiting for exclusive library access") from error
        check_window()
        self.preflight()
        self.require_no_integrity_hold()
        self.audit.write("PASS exclusive library change guards")
        self.exclusive = True

    def call(self, operation: str, *arguments: str) -> tuple[int, str, dict]:
        """Forbid even SnapRAID status and diff during shared inventory."""
        require(self.exclusive)
        return super().call(operation, *arguments)


@contextmanager
def admitted(config, *, scan=False):
    """Keep maintenance excluded while allowing broker reads during inventory."""
    check_window()
    require(managed_installation())
    shared = scan and os.path.lexists(ARRAY_DIRECTORY / INTENT)
    with (JOURNAL / "lock").open("r+") as journal:
        acquire_journal(journal, shared=shared)
        if not os.path.lexists(JOURNAL / "state.json"):
            raise Pause("Waiting for the first completed OMV maintenance session")
        private_file(JOURNAL / "state.json", private=True)
        state = Coordinator(JOURNAL, DEFAULT_STATUS).state
        if not state or state.get("role") != "omv":
            raise Pause("No verified OMV maintenance session")
        if state["active"]:
            raise Pause("OMV maintenance is active or held for review")
        if not (0 < state.get("finished_at", 0) <= time.time() - 60):
            raise Pause("Waiting for confirmed OMV completion and the 60-second grace period")
        progress("Checking backup and SnapRAID guards")
        with ExitStack() as locks:
            try:
                usb = locks.enter_context(backup_lock())
                if shared:
                    workflow = locks.enter_context(LibraryScan())
                else:
                    workflow = locks.enter_context(Workflow(diff_timeout=600))
                    workflow.writer_lock()
            except BlockingIOError as error:
                raise Pause("Waiting for shared library access") from error
            except (BackupError, GuardedError) as error:
                if isinstance(error.__cause__, BlockingIOError):
                    raise Pause("USB backup or guarded array lock is busy") from error
                raise
            workflow.require_no_integrity_hold()
            active = remote(config, "check").get("active")
            if active is True:
                raise Pause("Media host maintenance is still active")
            require(active is False)
            check_window()
            yield workflow, (journal.fileno(), usb.fileno(), *workflow.fds)


def publish(settings, summary):
    """Only sanitized counts go to the media host, never the private plan."""
    from maintenance import library_status

    try:
        encoded = base64.urlsafe_b64encode(
            json.dumps(library_status(summary)).encode()
        ).decode()
        require(remote(settings, "library_status:" + encoded).get("library") is True)
    except (ValueError, TypeError, RuntimeError, OSError, subprocess.SubprocessError):
        LOG.warning("Library dashboard delivery failed; private state retained")
        return False
    return True


def verify_sources(config):
    """Preserve physical source enrollment and refuse a changed pool."""
    roots = check_sources(config)
    check_branches(config)
    for kind, root in roots.items():
        require(str(root) == config["sources"][kind] and root.name == kind)
    return roots


def receipt_file(row):
    """Use an internally generated filename under the private state directory."""
    require(uuid.UUID(hex=row["id"]).hex == row["id"])
    return STATE / "receipts" / (row["id"] + ".json")


def due(item, cached, now):
    """Spread retesting over twelve Sunday buckets, with immediate checks for changes."""
    if (
        not cached
        or cached[0] != item.token
        or cached[1] not in ("passed", "damaged")
        or cached[2] > now
    ):
        return True
    bucket = int.from_bytes(hashlib.sha256(item.path.encode()).digest()[:4], "big") % 12
    return now - cached[2] >= 83 * 86400 or (
        now // WEEK % 12 == bucket and now - cached[2] >= 6 * 86400
    )


def budget(gate):
    """Conservatively count moves and purges as possible removals under both guards."""
    counts = gate["counts"]
    total = sum(
        counts[k]
        for k in ("equal", "removed", "updated", "moved", "restored", "relocated")
    )
    allowed = (
        (total * gate["max_percent"] - 1) // 100 - counts["removed"] - counts["updated"]
    )
    return max(0, min(50, allowed, gate["limits"]["removed"] - counts["removed"]))


class Worker:
    """One locked run. A new process rebuilds all destructive decisions from live evidence."""

    def __init__(self, config, db, workflow, guards):
        self.config = config
        self.db = db
        self.workflow = workflow
        self.guards = guards
        self.roots = verify_sources(config)
        self.apps = {k: Arr(k, config["apps"][k]) for k in KINDS}
        self.user = config["decoder_user"]
        self.summary = Counter(
            dict.fromkeys(
                (
                    "moved",
                    "released",
                    "checked",
                    "bytes",
                    "videos",
                    "registered",
                    "pruned",
                    "deferred",
                    "interrupted",
                    "missing_movies",
                    "duplicate_seasons",
                ),
                0,
            )
        )
        self.empty = {}
        self.remaining = None
        self.receipts = []
        self.rechecked = set()
        self.started = time.monotonic()

    def before_change(self):
        """Revalidate both dependencies and physical roots at each external action."""
        check_window()
        self.db.ping()
        for api in self.apps.values():
            api.available()
        require(self.roots == verify_sources(self.config))
        self.workflow.require_no_integrity_hold()
        check_window()

    def capacity(self):
        """Check guarded SnapRAID diff once, only if a filesystem change is planned."""
        if self.remaining is None:
            check_window()
            self.workflow.status()
            gate = self.workflow.diff()
            self.workflow.thresholds()
            self.remaining = budget(gate)
        if not self.remaining:
            self.summary["deferred"] += 1
            return False
        self.remaining -= 1
        return True

    def save(self, row):
        """Local intent is authoritative, PostgreSQL is an audit mirror, never a path source."""
        atomic_json(receipt_file(row), row, 0o600)
        if "captured" in row:
            self.db.record(row)

    def load(self):
        """Surface interrupted captures for review rather than guessing their result."""
        private_directory(STATE / "receipts")
        for path in sorted((STATE / "receipts").glob("*.json")):
            check_window()
            row = json.loads(private_file(path, private=True))
            require(path == receipt_file(row))
            if "captured" not in row:
                self.summary["interrupted"] += 1
                continue
            self.db.record(row)
            if row.get("purged"):
                path.unlink()
                continue
            self.receipts.append(row)

    def repairs(self):
        """Never initiate a search without a verified damaged-file receipt."""
        for row in self.receipts:
            if row.get("repair") not in (None, "verified", "failed", "uncertain"):
                self.before_change()
                repair(
                    self.apps[row["kind"]],
                    row,
                    self.roots[row["kind"]],
                    self.user,
                    self.guards,
                    self.save,
                )

    def check_files(self, index, items, cache):
        """Flush small batches of playback checkpoints even at a maintenance boundary."""
        results = {}
        pending = []
        root = self.roots[index.kind]
        try:
            for path, f in items.items():
                if f.category != "video" and path not in index.managed:
                    continue
                scan_checkpoint()
                cached = cache.get(f.key)
                now = int(time.time())
                if due(f, cached, now) and not (
                    cached
                    and cached[0] == f.token
                    and cached[1] == "unknown"
                    and 0 <= now - cached[2] < 86400
                ):
                    result = playback(root, f, self.user, self.guards)
                    self.summary["checked"] += 1
                    pending.append((*f.key, f.token, result, now))
                    if len(pending) >= 50:
                        self.db.checkpoint(pending)
                        pending.clear()
                        progress("Checking playback", checked=self.summary["checked"])
                    results[path] = (result, now)
                else:
                    results[path] = cached[1:]
        finally:
            self.db.checkpoint(pending)
        return results

    def quarantine(self, index, items, path, reason, keepers):
        """Fresh ownership plus fresh playback is mandatory even with a cache hit."""
        if not self.capacity():
            return
        kind = index.kind
        item = items[path]
        root = self.roots[kind]
        self.before_change()
        for keeper in keepers:
            check_window()
            if items[keeper] in self.rechecked:
                continue
            if playback(root, items[keeper], self.user, self.guards) != "passed":
                self.summary["deferred"] += 1
                return
            self.rechecked.add(items[keeper])
        row = dict(
            id=uuid.uuid4().hex,
            kind=kind,
            path=path,
            size=item.size,
            reason=reason,
            original=item.version,
            keepers=keepers,
            title_id=index.owner(path),
            external=index.titles[index.owner(path)][index.api.external],
            time=int(time.time()),
        )
        if reason == "damaged":
            if playback(root, item, self.user, self.guards) != "damaged":
                self.summary["deferred"] += 1
                return
            row.update(targets(index, path))
            if any(
                r.get("external") == row["external"]
                and r["kind"] == kind
                and set(r.get("episodes", [])) == set(row["episodes"])
                for r in self.receipts
            ):
                self.summary["deferred"] += 1
                return
        ident = index.owner(path)
        self.before_change()
        index.fresh(ident)
        for keeper in keepers:
            with opened(root, items[keeper]):
                pass
        check_window()
        self.save(row)
        row["captured"] = capture(root, item, row["id"])
        row["time"] = int(time.time())
        self.save(row)
        self.receipts.append(row)
        self.summary["moved"] += 1
        prune_empty(root, path, set(index.folders))
        items.pop(path)

    def can_expire(self, row, groups):
        """Do not purge a duplicate whose managed replacement has since disappeared."""
        if row["reason"] not in ("duplicate", "damaged"):
            return True
        index, items, _, _ = next(
            group for group in groups if group[0].kind == row["kind"]
        )
        if (
            index.titles.get(row["title_id"], {}).get(index.api.external)
            != row["external"]
        ):
            return False
        if not row.get("keepers") or any(
            p not in items or index.managed.get(p) != row["title_id"]
            for p in row["keepers"]
        ):
            return False
        index.fresh(row["title_id"])
        for p in row["keepers"]:
            check_window()
            if (
                playback(self.roots[row["kind"]], items[p], self.user, self.guards)
                != "passed"
            ):
                return False
        return True

    def changes_due(self, proposals) -> bool:
        """Leave a review-only inventory shared when no receipt needs work."""
        return any(reason != "review" for _, _, reason, _ in proposals) or any(
            row.get("repair") not in (None, "verified", "failed", "uncertain")
            or (row.get("repair", "verified") == "verified" and time.time() >= row["time"] + WEEK)
            for row in self.receipts
        )

    def apply(self, groups):
        """Handle existing captures first, then authorized cleanup and exact registrations."""
        for row in self.receipts:
            if (
                time.time() >= row["time"] + WEEK
                and row.get("repair", "verified") == "verified"
                and self.can_expire(row, groups)
                and self.capacity()
            ):
                self.before_change()
                self.summary["released"] += purge(self.roots[row["kind"]], row)
                row["purged"] = int(time.time())
                self.save(row)
                receipt_file(row).unlink()
        for index, items, checks, actions in groups:
            # Prioritize confirmed damage over optional cleanup under the removal cap.
            for path, (reason, keep) in sorted(
                actions.items(), key=lambda pair: pair[1][0] != "damaged"
            ):
                if reason == "review":
                    continue
                self.quarantine(index, items, path, reason, keep)
            for path, version in self.empty[index.kind].items():
                if not self.capacity():
                    continue
                self.before_change()
                index.fresh(index.owner(path))
                if remove_empty(self.roots[index.kind], path, version):
                    self.summary["pruned"] += 1
            for folder, external in index.registrations.items():
                if self.summary["registered"] >= 50:
                    self.summary["deferred"] += 1
                    continue
                self.before_change()

                # The discovery result may be hours old on a first scan.
                for candidate in items.values():
                    if (
                        Path(candidate.path).parts[0] == folder
                        and candidate.category == "video"
                    ):
                        with opened(self.roots[index.kind], candidate):
                            pass
                with directory(self.roots[index.kind] / folder):
                    if index.api.register(folder, external):
                        self.summary["registered"] += 1
        self.repairs()

    def scan(self, preview):
        """No action until both inventories, all API calls and the plan have succeeded."""
        cache = self.db.cache()
        groups = []
        proposals = []
        for kind, api in self.apps.items():
            progress("Reading " + api.route + " inventory")
            scan_checkpoint()
            index = Index(api, scan_checkpoint)
            empty = {}
            items = {
                f.path: f for f in discover(kind, self.roots[kind], scan_checkpoint, empty)
            }
            # Empty managed roots, unknown directories and system folders stay in place.
            self.empty[kind] = {
                path: version
                for path, version in empty.items()
                if index.owner(path) in index.titles
                and index.owner(path) not in index.busy
                and re.fullmatch(
                    r"(?i)season[ ._-]*\d+|extras|trailers|samples|featurettes",
                    Path(path).name,
                )
            }
            proposals.extend([kind, p, "empty", []] for p in self.empty[kind])
            index.identify(items.values(), scan_checkpoint)
            progress("Checking playback", files=len(items))
            checks = self.check_files(index, items, cache)
            actions = plan(items, index, {p: r for p, (r, _) in checks.items()})
            self.summary["duplicate_seasons"] += duplicate_seasons(index, actions)
            proposals.extend(
                [kind, p, r, keepers] for p, (r, keepers) in actions.items()
            )
            proposals.extend(
                [kind, p, "register", external]
                for p, external in index.registrations.items()
            )
            groups.append((index, items, checks, actions))
        scan_checkpoint()
        require(self.roots == verify_sources(self.config))
        if preview:
            atomic_json(STATE / "preview.json", {"proposals": proposals}, 0o600)
        elif self.changes_due(proposals):
            progress("Validating proposed changes")
            self.workflow.writer_lock()
            self.before_change()
            self.apply(groups)
        # Current inventory reflects moves. Keep the original action counts separately.
        planned = Counter(reason for _, _, reason, _ in proposals)
        tables = snapshot(groups, self.summary)
        for name in ("sidecar", "extra", "duplicate", "damaged", "review", "empty"):
            self.summary[name] = planned[name]
        self.summary["elapsed"] = int(time.monotonic() - self.started)
        self.summary["updated"] = int(time.time())
        self.summary["mode"] = "preview" if preview else "automatic"
        self.stats()
        check_window()
        progress("Publishing catalog")
        self.db.publish(tables, uuid.uuid4().hex, dict(self.summary))
        return dict(self.summary)

    def stats(self):
        """Include retained storage and outstanding repairs without exposing file names."""
        active = [r for r in self.receipts if not r.get("purged")]
        self.summary["quarantined"] = sum(r["size"] for r in active)
        self.summary["repairs"] = sum(
            r.get("repair", "verified") != "verified" for r in active
        )
        self.summary["failed"] = sum(
            r.get("repair") in ("failed", "uncertain") for r in active
        )


def notify(title, message, priority=0):
    """Delivery failures are isolated from the library and maintenance journals."""
    try:
        token, user = pushover_keys(root_config(REMOTE_CONFIG).get("pushover", {}))
        if token:
            send_pushover(token, user, title, message, priority)
    except (ValueError, RuntimeError, OSError, AttributeError):
        LOG.warning("Library Pushover settings unavailable")


def report(summary):
    """Send one bounded, count-only weekly summary with explicit review warnings."""
    s = Counter(summary)
    notify(
        "Media Manager — Library " + s["mode"],
        f"Movies {s['movies']} · Series {s['tv_series']} · Episodes {s['tv_episodes']}\n"
        f"Files {s['media_files']} · Checked {s['checked']} · Damaged {s['damaged']}\n"
        f"Duplicates {s['duplicate']} · Extras {s['extra']+s['sidecar']} · Review {s['review']}\n"
        f"Missing movies {s['missing_movies']} · Missing episodes {s['missing_episodes']}\n"
        f"Registered {s['registered']} · Quarantined {s['moved']} · Pending repairs {s['repairs']}\n"
        f"Deferred {s['deferred']} · Interrupted {s['interrupted']} · Failed repairs {s['failed']}\n"
        f"Released {s['released']/1024**3:.2f} GiB · Elapsed {s['elapsed']}s",
        priority=int(bool(s["failed"] or s["interrupted"])),
    )


def progress(stage, **counts):
    """Leave bounded operator diagnostics outside the maintenance journal."""
    atomic_json(
        STATE / "progress.json",
        dict(stage=stage, observed=int(time.time()), **counts),
        0o600,
    )


def scan_due(control, current):
    """Apply the same preview and weekly approval rules to the worker and status."""
    preview = control["enabled"] is False
    require(
        type(control["enabled"]) is bool
        and (preview or control.get("reviewed") is True)
    )
    return not control.get("reviewed") if preview else control.get("slot", "") < current


def run_tick():
    """Resume the latest weekly slot after holds, or poll only outstanding repairs."""
    config = json.loads(private_file(CONFIG, private=True))
    control = json.loads(private_file(CONTROL, private=True))
    current = slot(clock())
    preview = control["enabled"] is False
    scan = scan_due(control, current)
    if not scan and not control.get("pending") and not control.get("delivery"):
        return
    scan_checkpoint()
    progress("Checking library prerequisites")
    settings = root_config(REMOTE_CONFIG)
    with admitted(settings, scan=scan) as (workflow, guards):
        # A competing cron tick or installer may have finished while we waited.
        require(
            json.loads(private_file(CONTROL, private=True)) == control
            and json.loads(private_file(CONFIG, private=True)) == config
        )
        progress("Connecting to PostgreSQL")
        with catalog(config["database"]) as db:
            progress("Validating library mounts and receipts")
            worker = Worker(config, db, workflow, guards)
            worker.load()
            previous_failed = control.get("summary", {}).get("failed", 0)
            if scan:
                summary = worker.scan(preview)
                control.update(
                    slot=current, summary=summary, reviewed=True, delivery=True
                )
            elif control.get("pending") and not preview:
                worker.repairs()
                worker.stats()
                for field in ("quarantined", "repairs", "failed", "interrupted"):
                    control["summary"][field] = worker.summary[field]
                control["delivery"] = True
            control["pending"] = any(
                r.get("repair") not in (None, "verified", "uncertain", "failed")
                for r in worker.receipts
            )
            atomic_json(CONTROL, control, 0o600)
            if scan:
                report(control["summary"])
            elif worker.summary["failed"] > previous_failed:
                notify(
                    "Media Manager — Library repair needs review",
                    "A repair failed or has an uncertain result. Inspect library-status on OMV.",
                    priority=1,
                )
            if publish(settings, control["summary"]):
                control["delivery"] = False
                atomic_json(CONTROL, control, 0o600)
            (STATE / "failure.json").unlink(missing_ok=True)
            (STATE / "progress.json").unlink(missing_ok=True)


@contextmanager
def worker_lock(*, probe=False):
    """Serialize library ticks on the private directory, independently of maintenance."""
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if probe else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        os.close(fd)


def status_report():
    """Describe live worker ownership and saved observations without probing media."""
    with worker_lock(probe=True) as free:
        running = not free
    report = root_config(STATE / "control.json")
    for name, key in (("progress", "last_progress"), ("failure", "last_error")):
        try:
            report[key] = root_config(STATE / (name + ".json"))
        except FileNotFoundError:
            pass
    previous = report.get("last_progress", {})
    waiting = previous.get("stage") == "Waiting"
    if running:
        if waiting:
            report.update(status="waiting", reason=previous["reason"])
        else:
            report.update(status="running", reason=previous.get("stage", "Starting library check"))
    elif report.get("last_error") and not waiting:
        report.update(status="error", reason="Library check failed. See last_error.")
    elif scan_due(report, slot(clock())) or report.get("pending") or report.get("delivery"):
        try:
            check_window()
        except Pause as pause:
            reason = str(pause)
        else:
            reason = "Waiting for the next scheduled library check"
            if waiting and previous["reason"] != WINDOW_REASON:
                reason = previous["reason"]
        report.update(status="waiting", reason=reason)
    else:
        reason = "No weekly scan due" if report["enabled"] else "Inventory ready for review"
        report.update(status="idle", reason=reason)
    return report


def tick():
    """Keep overlapping cron attempts from replacing the active worker's diagnostics."""
    private_directory(STATE)
    with worker_lock() as acquired:
        if not acquired:
            return 0
        return _run_exclusive()


def _run_exclusive():
    """A cron error never changes the maintenance journal or prints credentials."""
    try:
        run_tick()
        return 0
    except Pause as pause:
        progress("Waiting", reason=str(pause))
        return 0
    except Exception as error:
        # The DB driver is optional on non-enrolled hosts. Never expose a DSN,
        # remote reply or private path through cron mail.
        name = type(error).__name__
        LOG.error(
            "Library processing withheld (%s). Check library-status on OMV.", name
        )
        # A failed retry supersedes any earlier waiting observation.
        if (STATE / "progress.json").exists():
            previous = root_config(STATE / "progress.json")
            if previous.get("stage") == "Waiting":
                (STATE / "progress.json").unlink(missing_ok=True)
        if not (STATE / "failure.json").exists():
            atomic_json(
                STATE / "failure.json", dict(error=name, at=int(time.time())), 0o600
            )
            notify(
                "Media Manager — Library inspection stopped",
                name + "; inspect OMV library-status.",
                priority=1,
            )
        return 1
