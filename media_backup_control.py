"""Integrated backup configuration, process supervision and read-only progress.

The coordinator owns the production maintenance lock. Its forked worker inherits
that lock and the standalone mirror lock until every write has ended. A worker
checks its parent identity at each checkpoint; an uninterruptible kernel write
can retain the hold and must never be represented as safely terminated.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import logging
import math
import re
import socket
import subprocess
import os
from pathlib import Path
import signal
import stat
import threading
import time

import media_backup as engine
import media_backup_health as health
from media_backup_common import (
    BackupError,
    LOCK,
    STATE,
    atomic_json,
    cmd,
    notify,
    require,
)

LOG = logging.getLogger(__name__)
WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
ARRAY_LOCK_DIRECTORY = Path("/var/lib/torrent-guard-maintenance-array")
HEALTH_CRON = "/etc/cron.d/torrent-guard-media-backup-health"
# Debian cron follows its daemon timezone, so a minute tick checks Eastern time.
# The persistent date slot makes 07:00 DST-safe without relying on CRON_TZ support.
HEALTH_SCHEDULE = (
    "# media-manager USB health; Eastern schedule checked by the command\n"
    "* * * * * root /usr/local/sbin/media-maintenance backup-daily-health\n"
)


def monthly_configuration(raw: dict | None) -> dict:
    """Validate the monthly policy; schedule follows the first weekly slot."""
    raw = {} if raw is None else raw
    require(
        isinstance(raw, dict) and not set(raw) - {"enabled", "full_checksums", "weekday"},
        "Invalid monthly_verification settings",
    )
    settings = {"enabled": True, "full_checksums": False, "weekday": "monday", **raw}
    require(
        all(type(settings[key]) is bool for key in ("enabled", "full_checksums")),
        "Monthly verification settings must be boolean",
    )
    require(settings["weekday"] in ("monday", "after_backup"), "Invalid monthly verification weekday")
    return settings


def monthly_plan(config: dict, session_date: datetime, history: dict) -> dict | None:
    """Freeze a single monthly slot from the original first-week backup date."""
    settings = config.get("monthly_verification", {"enabled": False})
    slot = session_date.strftime("%Y-%m")
    if settings.get("enabled") and settings.get("weekday", "after_backup") == "after_backup" and session_date.day <= 7 and slot not in history:
        return {
            "slot": slot,
            "status": "pending",
            "full_checksums": settings.get("full_checksums", False),
        }
    return None


def configuration(raw: dict | None) -> dict:
    """Validate one source of truth before a session snapshots its backup plan."""
    raw = {} if raw is None else raw
    require(isinstance(raw, dict), "media_backup must be an object")
    from media_backup_power import configuration as power_configuration

    defaults = dict(
        engine.DEFAULT,
        **health.HEALTH_DEFAULTS,
        enabled=False,
        weekday="thursday",
        daily_health_enabled=True,
        daily_health_time="07:00",
        power_management=power_configuration(None),
        monthly_verification=monthly_configuration(None),
    )
    require(not set(raw) - set(defaults), "Unknown media_backup configuration setting")
    config = dict(defaults, **raw)
    config["power_management"] = power_configuration(raw.get("power_management"))
    config["monthly_verification"] = monthly_configuration(raw.get("monthly_verification"))
    if config["weekday"] == "monday":
        if "weekday" not in (raw.get("monthly_verification") or {}):
            # Preserve existing Monday-backup installations' single-cycle policy.
            config["monthly_verification"]["weekday"] = "after_backup"
        require(config["monthly_verification"]["weekday"] == "after_backup",
                "Monday backups require monthly weekday after_backup to avoid overlapping inventories")
    for key in (
        "enabled",
        "daily_health_enabled",
        "smart",
        "smart_required",
        "verify_new_files",
        "delete_stale",
        "allow_tv_eviction_for_movies",
    ):
        require(type(config[key]) is bool, key + " must be boolean")
    bounds = {
        "reserve_gib": (2, 1000000),
        "scratch_gib": (1, 1000000),
        "max_stale_percent": (1, 100),
        "smart_poll_seconds": (30, 3600),
        "max_thermal_pause_seconds": (30, 86400),
        "transfer_stall_seconds": (30, 86400),
        "progress_interval_seconds": (1, 60),
        "mount_check_seconds": (1, 300),
        "bandwidth_mib_per_second": (0, 100000),
        "temperature_warn_c": (1, 69),
        "temperature_pause_c": (1, 69),
        "temperature_resume_below_c": (1, 69),
        "temperature_abort_c": (1, 70),
    }
    for key, (low, high) in bounds.items():
        require(
            type(config[key]) is int and low <= config[key] <= high,
            f"{key} must be an integer between {low} and {high}",
        )
    require(
        config["reserve_gib"] > config["scratch_gib"],
        "Reserve must exceed scratch space",
    )
    require(
        0
        < config["temperature_resume_below_c"]
        <= config["temperature_warn_c"]
        < config["temperature_pause_c"]
        < config["temperature_abort_c"]
        <= 70,
        "Invalid USB thermal thresholds",
    )
    require(config["weekday"] in WEEKDAYS, "Invalid weekly backup day")
    require(
        config["layout"] == "root-v1", "Only the existing root-v1 layout is supported"
    )
    require(
        isinstance(config["daily_health_time"], str)
        and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", config["daily_health_time"]),
        "Daily health time must be HH:MM Eastern",
    )
    require(
        isinstance(config["sources"], dict)
        and set(config["sources"]) == set(engine.CATEGORIES),
        "Sources must contain movies and tv_shows",
    )
    for key in ("source_mounts", "required_mounts"):
        require(isinstance(config[key], dict), key + " must be an object")
    for value in (
        *config["sources"].values(),
        config["backup_mount"],
        config["mergerfs_pool"],
        config["smart_device"],
    ):
        require(
            isinstance(value, str)
            and (not value or Path(value).is_absolute())
            and "\x00" not in value,
            "Backup paths must be absolute",
        )
    require(
        isinstance(config["smart_device_type"], str)
        and (
            not config["smart_device_type"]
            or re.fullmatch(r"[A-Za-z0-9_,+.-]{1,64}", config["smart_device_type"])
        ),
        "Invalid SMART device type",
    )
    require(isinstance(config["backup_uuid"], str), "Backup UUID must be a string")
    require(
        not config["smart_required"] or config["smart"],
        "Required SMART cannot be disabled",
    )
    if config["enabled"]:
        require(
            all(config["sources"].values())
            and config["backup_mount"]
            and config["backup_uuid"],
            "Enabled backup requires registered source and USB paths",
        )
        require(
            set(config["source_mounts"]) == set(engine.CATEGORIES),
            "Register both source identities before enabling",
        )
    return config


@contextmanager
def backup_lock():
    """Interoperate with standalone v1.3; never replace or unlink this lock."""
    descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as stream:
        require(
            stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
            and os.fstat(stream.fileno()).st_uid == os.geteuid(),
            f"Unsafe backup lock: {LOCK}",
        )
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError(
                f"A media backup or independent SMART check is active; backup lock is busy: {LOCK}"
            ) from exc
        from media_backup_common import ACTIVE_LOCK_FDS

        ACTIVE_LOCK_FDS.add(stream.fileno())
        try:
            yield stream
        finally:
            ACTIVE_LOCK_FDS.discard(stream.fileno())


@contextmanager
def array_job_lock(directory: Path | None = None):
    """Share exclusion with guarded sync/scrub even for external manual launches."""
    from media_read_admission import AdmissionError, maintenance_priority

    directory = ARRAY_LOCK_DIRECTORY if directory is None else directory
    descriptor = os.open(
        directory / "media-array.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "r+") as stream:
        require(
            stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
            and os.fstat(stream.fileno()).st_uid == os.geteuid(),
            "Unsafe array/USB lock",
        )
        try:
            with maintenance_priority(directory):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("Another guarded array job is active") from exc
        except AdmissionError as exc:
            raise BackupError(str(exc)) from exc
        from media_backup_common import ACTIVE_LOCK_FDS

        ACTIVE_LOCK_FDS.add(stream.fileno())
        try:
            yield stream
        finally:
            ACTIVE_LOCK_FDS.discard(stream.fileno())


def process_identity(pid: int) -> dict | None:
    """Bind cancellation/recovery to boot ID and Linux process start ticks."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return None  # Only an absent PID stat is independent process-absence proof.
    try:
        fields = raw.rsplit(")", 1)[1].split()
        start = fields[19]
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except (OSError, IndexError) as error:
        raise BackupError('Worker identity cannot be verified; preserve the hold') from error
    require(start.isdigit() and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot),
            'Worker boot/start identity is invalid; preserve the hold')
    return {'pid': pid, 'start': start, 'boot': boot}


def process_alive(identity: dict | None) -> bool:
    """Unknown identity is unsafe; a vanished process is independent absence."""
    if not isinstance(identity, dict) or type(identity.get("pid")) is not int:
        raise BackupError("Missing backup process identity; preserve hold for review")
    current = process_identity(identity["pid"])
    return current == identity


class Progress:
    """Persist transfer observations locally, independent of USB availability."""

    def __init__(
        self,
        config: dict,
        monitor: health.HealthMonitor,
        session: str,
        parent: int | None = None,
    ):
        self.config, self.monitor, self.session = config, monitor, session
        self.started = time.monotonic()
        self.last_activity = self.started
        self.last_progress = 0.0
        self.last_mount_check = 0.0
        self.bytes = 0
        self.rate_bytes = 0
        self.rate_time = self.started
        self.current_rate = None
        self.completed = 0
        self.planned_files = None
        self.planned_bytes = None
        self.current = ""
        self.file_bytes = 0
        self.file_size = None
        self.parent = os.getppid() if parent is None else parent
        self.stop = threading.Event()
        atomic_json(
            STATE / "progress.json",
            {
                "session": session,
                "status": "running",
                "updated_at": time.time(),
                "health": monitor.report(),
            },
        )
        self.watch = threading.Thread(target=self.watchdog, daemon=True)
        self.watch.start()

    def watchdog(self):
        """Detect loss of coordinator, stalls and USB disappearance during I/O."""
        last_report = 0.0
        while not self.stop.wait(1):
            if (
                time.monotonic() - last_report
                >= self.config["progress_interval_seconds"]
            ):
                try:
                    path = STATE / "progress.json"
                    observed = json.loads(path.read_text())
                    if observed.get("session") == self.session:
                        observed.update(
                            updated_at=time.time(),
                            health=self.monitor.report(),
                            status="paused" if self.monitor.paused else "running",
                            elapsed_seconds=int(time.monotonic() - self.started),
                        )
                        atomic_json(path, observed)
                    last_report = time.monotonic()
                except (OSError, ValueError):
                    self.monitor.fail("Local backup progress journal unavailable")
                    return
            if os.getppid() != self.parent:
                self.monitor.fail("Coordinator exited; backup cancellation requested")
                self.monitor.cancelled.set()
                return
            if self.monitor.paused:
                if (
                    self.monitor.pause_started is not None
                    and time.monotonic() - self.monitor.pause_started
                    >= self.config["max_thermal_pause_seconds"]
                ):
                    self.monitor.fail("Maximum thermal pause duration exceeded")
                    return
                self.last_activity = time.monotonic()
            elif (
                time.monotonic() - self.last_activity
                > self.config["transfer_stall_seconds"]
            ):
                self.monitor.fail(
                    "Storage transfer stalled; awaiting worker termination"
                )
                self.monitor.cancelled.set()
                return

    def planned(self, mirror):
        """Record byte-based transfer work without counting upgrades twice."""
        entries = [
            e
            for k in engine.CATEGORIES
            for p, e in mirror.src[k].items()
            if p not in mirror.dst[k] or not e.matches(mirror.dst[k][p])
        ]
        self.planned_files, self.planned_bytes = len(entries), sum(
            e.size for e in entries
        )
        self.publish(mirror, force=True)

    def file_complete(self):
        """Advance completed-copy count after atomic commit."""
        self.completed += 1

    def checkpoint(self, mirror):
        """Check cancellation and mounts before chunks and destructive operations."""
        require(os.getppid() == self.parent, "Coordinator exited; writes refused")
        self.monitor.checkpoint()
        now = time.monotonic()
        if now - self.last_mount_check >= self.config["mount_check_seconds"]:
            mirror.guard()
            engine.check_sources(self.config)
            engine.check_branches(self.config)
            self.last_mount_check = now
        self.last_activity = time.monotonic()
        self.publish(mirror)

    def transferred(self, category, path, written, size, chunk_size, mirror):
        """Observe bounded writes and apply an interruptible bandwidth budget."""
        self.last_activity = time.monotonic()
        self.bytes += chunk_size
        self.current = category + "/" + str(path)
        self.file_bytes, self.file_size = written, size
        limit = self.config["bandwidth_mib_per_second"] * 1024**2
        if limit:
            # Intentional throttling is activity, not a storage stall.
            deadline = time.monotonic() + chunk_size / limit
            while time.monotonic() < deadline:
                self.monitor.checkpoint()
                self.last_activity = time.monotonic()
                self.stop.wait(min(0.25, max(0, deadline - time.monotonic())))
        self.publish(mirror)

    def publish(self, mirror, force=False):
        """Keep a bounded progress snapshot off the USB drive."""
        now = time.monotonic()
        if (
            not force
            and now - self.last_progress < self.config["progress_interval_seconds"]
        ):
            return
        self.last_progress = now
        self.current_rate = max(0, self.bytes - self.rate_bytes) / max(
            0.001, now - self.rate_time
        )
        self.rate_bytes, self.rate_time = self.bytes, now
        elapsed = max(0.001, now - self.started)
        stats = dict(mirror.stats)
        coverage = {}
        for category in engine.CATEGORIES:
            source, dest = mirror.src.get(category, {}), mirror.dst.get(category, {})
            coverage[category] = (
                100
                * sum(p in dest and e.matches(dest[p]) for p, e in source.items())
                / len(source)
                if source
                else None
            )
        filesystem = os.statvfs(mirror.root)
        data = {
            "session": self.session,
            "activity": getattr(self, "activity", "backup"),
            "updated_at": time.time(),
            "status": "paused" if self.monitor.paused else "running",
            "current_file": self.current,
            "file_bytes": self.file_bytes,
            "file_size": self.file_size,
            "files_completed": self.completed,
            "files_planned": self.planned_files,
            "bytes_transferred": self.bytes,
            "planned_bytes": self.planned_bytes,
            "elapsed_seconds": int(elapsed),
            "average_bytes_per_second": self.bytes / elapsed,
            "current_bytes_per_second": 0 if self.monitor.paused else self.current_rate,
            "eta_seconds": (
                (self.planned_bytes - self.bytes) / (self.bytes / elapsed)
                if self.bytes and self.planned_bytes and not self.monitor.paused
                else None
            ),
            "capacity_bytes": filesystem.f_blocks * filesystem.f_frsize,
            "free_bytes": filesystem.f_bavail * filesystem.f_frsize,
            "reserve_bytes": mirror.reserve,
            "coverage": coverage,
            "counts": stats,
            "health": self.monitor.report(),
        }
        if ((stats.get('blocked_movies', 0) or stats.get('skipped_tv_shows', 0))
                and all(category in mirror.src and category in mirror.dst for category in engine.CATEGORIES)):
            data['capacity_shortfall'] = engine.remaining_capacity(
                mirror.src, mirror.dst, getattr(mirror, 'upgrades', {}),
                free=data['free_bytes'], block=filesystem.f_frsize,
                reserve=mirror.reserve, scratch=mirror.scratch)
        atomic_json(STATE / "progress.json", data)


FAILURE_LABELS = {
    "storage_io": "Storage I/O error",
    "usb_unavailable": "USB filesystem unavailable",
    "thermal_abort": "USB temperature reached abort threshold",
    "thermal_pause_timeout": "Maximum cooling pause exceeded",
    "transfer_stall": "Storage transfer stalled",
    "smart_unavailable": "Required SMART unavailable",
    "smart_counter_increase": "USB SMART counters increased",
    "capacity": "Movie coverage blocked by capacity",
    "cancelled": "Backup cancelled",
    "source_changed": "Production source identity or inventory changed",
    "validation": "Backup validation failed",
    "worker_exit": "Backup worker exited without a valid report",
    "launch_failed": "Backup worker could not start",
}


def failure_code(exception: BaseException) -> str:
    """Map private exceptions to fixed public labels without leaking paths/output."""
    import errno

    if isinstance(exception, OSError):
        if exception.errno in (errno.ENODEV, errno.EROFS, errno.ENOENT):
            return "usb_unavailable"
        return "storage_io"
    text = str(exception).lower()
    for code, words in (
        ("thermal_pause_timeout", ("maximum thermal",)),
        ("thermal_abort", ("abort threshold",)),
        ("transfer_stall", ("stalled",)),
        ("smart_counter_increase", ("counter", "unacknowledged")),
        ("smart_unavailable", ("smart",)),
        ("capacity", ("capacity", "movie coverage")),
        ("cancelled", ("cancel", "coordinator exited")),
        ("source_changed", ("source changed", "source mount", "required source")),
    ):
        if any(word in text for word in words):
            return code
    return "validation"


def record_failed_attempt(session: str, code: str, operation: str = "backup") -> dict:
    """Replace a stale success report when launch/crash produced no valid report."""
    report = {
        "session": session,
        "status": "failed",
        "failure_code": code,
        "finished_at": time.time(),
        "elapsed_seconds": 0,
    }
    name = "last-verify" if operation == "verify" else "last-run"
    report["operation"] = operation
    atomic_json(STATE / (name + ".json"), report)
    atomic_json(STATE / (name + "-summary.json"), report)
    return report


def reserve_monthly_verification(coordinator, report: dict) -> None:
    """Reserve Monday only from a successful scheduled backup with a saved inventory."""
    from media_backup_verification import manifest_path, validate_plan
    candidate = coordinator.state.get('verification_candidate')
    if not candidate or report.get('status') != 'complete' or coordinator.state.get('operation') == 'verify':
        return
    try:
        validate_plan(candidate)
        require(candidate['manifest_id'] == coordinator.state['session']
                and candidate['source_backup_slot'] == coordinator.state.get('backup_weekly_slot'),
                'Monthly inventory is not bound to this scheduled backup')
        require((report.get('verification_manifest') or {}).get('manifest_id') == candidate['manifest_id'],
                'Successful backup did not provide its saved inventory')
        path = manifest_path(STATE, candidate)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                'Completed backup inventory is missing or unsafe')
        slot = candidate['slot']
        if slot not in coordinator.state['verification_history']:
            coordinator.state['verification_plans'][slot] = dict(candidate)
            coordinator.state['verification_history'][slot] = 'pending'
            atomic_json(STATE / 'monthly-verification.json', candidate)
    except (BackupError, OSError, ValueError, KeyError, TypeError) as error:
        LOG.warning('Monthly verification could not be reserved: %s', error)
        coordinator.notify('verification_inventory_missing', 'Monthly verification not scheduled',
                           'The completed backup inventory could not be validated. Thursday backup result is preserved; inspect OMV reports.', priority=1)


def run_worker(
    config: dict,
    session: str,
    trigger: str,
    allow_large_delete: bool = False,
    parent: int | None = None,
    operation: str = "backup",
    full: bool = False,
    monthly_verification: dict | None = None,
    verification_candidate: dict | None = None,
) -> int:
    """Execute the mirror in the coordinated worker; always save failure evidence."""
    from media_backup_common import configure_logging, notification_context

    configure_logging()
    notification_context(scope=session)
    monitor = health.HealthMonitor(config)
    from media_backup_power import record_health

    monitor.on_sample = lambda reading: record_health(config, reading)
    signal.signal(signal.SIGTERM, lambda *_: monitor.cancelled.set())
    signal.signal(signal.SIGINT, lambda *_: monitor.cancelled.set())
    mirror = None
    runtime = Progress(config, monitor, session, parent)
    started = time.monotonic()
    error = ""
    code = None
    verification = dict(monthly_verification) if monthly_verification else None
    captured_inventory = None
    try:
        from media_backup_power import prepare

        prepare(config, operation=operation, cancelled=monitor.cancelled, parent=parent)
        monitor.start()
        mirror = engine.Mirror(config)
        mirror.monitor = monitor
        mirror.allow_large_delete = allow_large_delete
        mirror.runtime = runtime
        notify(
            (
                "Media verification starting"
                if operation == "verify"
                else "Media backup starting"
            ),
            f"{socket.gethostname()}; trigger {trigger}\n"
            f'Available {engine.free_bytes(mirror.root)/engine.GIB:.1f} GiB; reserve {config["reserve_gib"]} GiB\n'
            + health.smart_text(monitor.latest),
        )
        if operation == "verify":
            runtime.activity = "verify"
            if verification and verification.get("manifest_id"):
                from media_backup_verification import verify_manifest
                verification.update(status="running", started_at=time.time(), session=session)
                atomic_json(STATE / "monthly-verification.json", verification)
                verify_manifest(mirror, verification, STATE)
                verification.update(status="complete", finished_at=time.time())
                atomic_json(STATE / "monthly-verification.json", verification)
            else:
                mirror.verify(full)
        else:
            mirror.sync()
            if verification_candidate:
                from media_backup_verification import capture_manifest
                captured_inventory = capture_manifest(mirror, verification_candidate, STATE)
            if verification:
                verification.update(
                    status="running", started_at=time.time(), session=session
                )
                atomic_json(STATE / "monthly-verification.json", verification)
                notify(
                    "Monthly media verification starting",
                    "Checking "
                    + (
                        "SHA-256 checksums"
                        if verification["full_checksums"]
                        else "file sizes and timestamps"
                    )
                    + "; Sonarr and Radarr remain stopped.",
                )
                runtime.activity = "verify"
                runtime.current = ""
                runtime.publish(mirror, force=True)
                mirror.verify(verification["full_checksums"])
                verification.update(status="complete", finished_at=time.time())
                atomic_json(STATE / "monthly-verification.json", verification)
    except (Exception, KeyboardInterrupt) as exc:
        # Local reports contain diagnostics, never credentials. Notifications use
        # a fixed reason and counters rather than arbitrary exception messages.
        error = str(exc)[:2000] or type(exc).__name__
        code = failure_code(exc)
        if verification and verification.get("status") != "complete":
            verification.update(
                status="failed", finished_at=time.time(), session=session
            )
            atomic_json(STATE / "monthly-verification.json", verification)
        LOG.error("Media backup stopped: %s", ascii(error))
        notify(
            (
                "Media verification failure"
                if operation == "verify"
                else "Media backup failure"
            ),
            FAILURE_LABELS[code]
            + "; inspect OMV local report.\n"
            + health.smart_text(monitor.latest),
            1,
        )
    finally:
        try:
            monitor.close(final=not error)
        except (OSError, BackupError, ValueError) as exc:
            error = error or "Final SMART observation failed: " + type(exc).__name__
        error = error or monitor.fatal
        if error and code is None:
            code = failure_code(BackupError(error))
        if runtime:
            runtime.stop.set()
            runtime.watch.join(timeout=2)
            try:
                if mirror is not None:
                    runtime.publish(mirror, force=True)
            except (OSError, BackupError):
                pass  # Failure report below lives on the host even after USB loss.
        report = {
            "session": session,
            "trigger": trigger,
            "status": "failed" if error else "complete",
            "error": error,
            "failure_code": code,
            "monthly_verification": verification,
            "verification_manifest": captured_inventory,
            "finished_at": time.time(),
            "elapsed_seconds": int(time.monotonic() - started),
            "counts": dict(mirror.stats) if mirror else {},
            "health": monitor.report(),
            "bytes_transferred": runtime.bytes if runtime else 0,
        }
        if error:
            try:
                diagnostics = cmd(
                    "journalctl", "-k", "-n", "40", "--no-pager", timeout=5
                )
                report["kernel_diagnostics"] = diagnostics.stdout[-8192:]
            except (OSError, subprocess.SubprocessError):
                report["kernel_diagnostics"] = "Unavailable"
        if mirror is not None:
            report.update(
                deleted_stale=mirror.deleted,
                evicted_tv=mirror.evicted,
                skipped_tv=mirror.skipped,
                blocked_movies=mirror.blocked_movies,
            )
        if runtime and (STATE / "progress.json").exists():
            observed = json.loads((STATE / "progress.json").read_text())
            if observed.get("session") == session:
                for key in (
                    "capacity_shortfall",
                    "coverage",
                    "capacity_bytes",
                    "free_bytes",
                    "reserve_bytes",
                    "planned_bytes",
                    "files_planned",
                    "files_completed",
                    "average_bytes_per_second",
                ):
                    report[key] = observed.get(key)
        report["operation"] = operation
        report_name = "last-verify" if operation == "verify" else "last-run"
        record_health(
            config, monitor.latest, monitor.peak if operation == "backup" else None
        )
        # Reports are saved before unmount/standby, only on a still-healthy USB.
        if mirror is not None and not error and not monitor.paused:
            try:
                mirror.guard()
                mirror.validate_root()
                atomic_json(mirror.meta / (report_name + ".json"), report)
            except (OSError, BackupError, ValueError) as exc:
                error = str(exc)[:2000] or type(exc).__name__
                code = failure_code(exc)
                report.update(
                    status="failed",
                    error=error,
                    failure_code=code,
                    usb_report_saved=False,
                )
                notify(
                    "USB backup report failure",
                    FAILURE_LABELS[code]
                    + "; USB-side report could not be saved. Inspect OMV local evidence.",
                    1,
                )
            else:
                report["usb_report_saved"] = True
        atomic_json(STATE / (report_name + ".json"), report)
        summary = {
            key: value
            for key, value in report.items()
            if key
            not in (
                "deleted_stale",
                "evicted_tv",
                "skipped_tv",
                "blocked_movies",
                "kernel_diagnostics",
                "error",
            )
        }
        summary["health"] = {
            key: value for key, value in report["health"].items() if key != "events"
        }
        atomic_json(STATE / (report_name + "-summary.json"), summary)
        if not error and operation == "backup":
            atomic_json(STATE / "last-success.json", report)
            atomic_json(STATE / "last-success-summary.json", summary)
        lines = [
            f'Result: {report["status"]}; elapsed {report["elapsed_seconds"]} seconds',
            f'Transferred: {report["bytes_transferred"]/engine.GIB:.2f} GiB',
        ]
        for category in engine.CATEGORIES:
            lines.append(
                category
                + ": "
                + ", ".join(
                    f'{key} {report["counts"].get(key+"_"+category,0)}'
                    for key in (
                        "added",
                        "replaced",
                        "upgraded",
                        "unchanged",
                        "deleted",
                        "evicted",
                        "skipped",
                    )
                )
            )
        lines += [
            f'Observed space released: {report["counts"].get("reclaimed_bytes", 0)/engine.GIB:.2f} GiB',
            (
                f'USB available: {report.get("free_bytes")/engine.GIB:.2f} GiB'
                if report.get("free_bytes") is not None
                else "USB available: unavailable"
            ),
            f'Movie coverage: {(report.get("coverage") or {}).get("movies", "unavailable")}; blocked movies {report["counts"].get("blocked_movies", 0)}',
            f'Upgrade candidates: movies {report["counts"].get("upgrade_candidates_movies", 0)}, TV {report["counts"].get("upgrade_candidates_tv_shows", 0)}',
            f'Initial temperature: {monitor.first.get("temperature_c", "unavailable")} C; final temperature: {monitor.latest.get("temperature_c", "unavailable")} C',
            f"Peak {monitor.peak} C; samples {monitor.samples}; thermal pauses {monitor.pause_count}; paused {round(monitor.pause_seconds)} seconds",
            health.smart_text(monitor.latest),
        ]
        if verification:
            lines.append(
                "Monthly verification: "
                + verification["status"]
                + "; "
                + (
                    "full checksums"
                    if verification["full_checksums"]
                    else "file sizes and timestamps"
                )
            )
        report["notification_message"] = "\n".join(lines)
        atomic_json(STATE / (report_name + ".json"), report)
    return 1 if error else 0


def supervise(coordinator, *, operation="backup", full=False) -> dict:
    """Fork once with inherited locks and wait for independently confirmed exit."""
    config = coordinator.state["media_backup_config"]
    session = coordinator.state["session"]
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with backup_lock(), array_job_lock():
        read_fd, write_fd = os.pipe()
        parent = os.getpid()
        pid = os.fork()
        if pid == 0:
            os.close(write_fd)
            try:
                # Parent commits identity before releasing the worker.
                require(
                    os.read(read_fd, 1) == b"1", "Coordinator did not authorize worker"
                )
                os.close(read_fd)
                if operation == "backup":
                    options = (
                        {
                            "monthly_verification": coordinator.state[
                                "monthly_verification"
                            ]
                        }
                        if coordinator.state.get("monthly_verification")
                        else {}
                    )
                    if coordinator.state.get("verification_candidate"):
                        options["verification_candidate"] = coordinator.state["verification_candidate"]
                    code = run_worker(
                        config,
                        session,
                        coordinator.state.get("backup_trigger", "weekly"),
                        coordinator.state.get("backup_allow_large_delete", False),
                        parent,
                        **options,
                    )
                else:
                    code = run_worker(
                        config,
                        session,
                        coordinator.state.get("backup_trigger", "manual"),
                        False,
                        parent,
                        operation="verify",
                        full=full,
                        **({"monthly_verification": coordinator.state["monthly_verification"]}
                           if coordinator.state.get("monthly_verification") else {}),
                    )

            except BaseException:
                LOG.exception(
                    "Backup worker exited unexpectedly; parent retains failure evidence"
                )
                code = 1
            os._exit(code)
        os.close(read_fd)
        try:
            identity = process_identity(pid)
            require(identity is not None, "Backup worker vanished before registration")
            coordinator.state["backup_process"] = identity
            coordinator.save()
            os.write(write_fd, b"1")
        finally:
            os.close(write_fd)
        last_publish = 0
        while True:
            done, result = os.waitpid(pid, os.WNOHANG)
            if done:
                coordinator.state["backup_process_terminated"] = True
                coordinator.state["backup_worker_exit_code"] = (
                    os.waitstatus_to_exitcode(result)
                )
                coordinator.save()
                break
            if time.monotonic() - last_publish >= 10:
                try:
                    coordinator.publish_backup()
                except Exception:
                    LOG.warning(
                        "Backup progress publication failed; worker remains tracked"
                    )
                last_publish = time.monotonic()
            time.sleep(1)
        path = STATE / (
            "last-verify.json" if operation == "verify" else "last-run.json"
        )
        report = json.loads(path.read_text()) if path.exists() else {}
        if report.get("session") != session:
            report = record_failed_attempt(session, "worker_exit", operation)
        elif os.waitstatus_to_exitcode(result) and report.get("status") != "failed":
            report = record_failed_attempt(session, "worker_exit", operation)
        coordinator.state["backup_worker_result"] = report["status"]
        coordinator.save()
        from media_backup_power import finish

        report["power_management"] = finish(
            config,
            operation=operation,
            success=report.get("status") == "complete",
            workers_terminated=True,
            storage_responsive=report.get("failure_code")
            not in ("storage_io", "usb_unavailable", "transfer_stall"),
        )
        atomic_json(path, report)
        summary = {
            key: value
            for key, value in report.items()
            if key
            not in (
                "notification_message",
                "deleted_stale",
                "evicted_tv",
                "skipped_tv",
                "blocked_movies",
                "kernel_diagnostics",
                "error",
            )
        }
        if isinstance(summary.get("health"), dict):
            summary["health"] = {
                key: value
                for key, value in summary["health"].items()
                if key != "events"
            }
        atomic_json(path.with_name(path.stem + "-summary.json"), summary)
        return report


def complete_notification(report: dict) -> None:
    """Deliver final media reporting only after power cleanup and safe restoration."""
    message = report.get("notification_message")
    if not message:
        return
    from media_backup_common import notification_context

    notification_context(scope=report["session"])
    notify(
        "Media "
        + ("verification" if report.get("operation") == "verify" else "backup")
        + " "
        + report["status"],
        message,
        1 if report["status"] == "failed" else 0,
    )


def managed_verification(config: dict, *, full=False) -> dict:
    """Supervise read-only verification with inherited locks and the USB lifecycle."""
    import uuid

    class Verification:
        def __init__(self):
            self.state = {
                "session": uuid.uuid4().hex,
                "media_backup_config": config,
                "operation": "verify",
                "backup_process_terminated": False,
            }

        def save(self):
            atomic_json(STATE / "verification-state.json", self.state)

        def publish_backup(self):
            return None  # Browser publication consumes cached host observations only.

    report = supervise(Verification(), operation="verify", full=full)
    complete_notification(report)
    require(
        report["status"] == "complete",
        "Media verification failed; inspect local report",
    )
    return report


def snapshot(config: dict, state: dict | None) -> dict:
    """Return bounded public fields; never expose configuration paths or secrets."""
    state = state or {}
    from media_backup_power import public_status

    result = {
        "enabled": config["enabled"],
        "power_management": public_status(config),
        "monthly_verification": {
            "enabled": config.get("monthly_verification", {}).get("enabled", False),
            "full_checksums": config.get("monthly_verification", {}).get("full_checksums", False),
            "weekday": config.get("monthly_verification", {}).get("weekday", "after_backup"),
        },
        "weekday": config["weekday"],
        "operation": state.get("operation", "backup"),
        "status": state.get("jobs", {}).get("media_backup", "idle"),
        "trigger": state.get("backup_trigger"),
        "result": state.get("backup_result"),
        "failure_code": state.get("backup_failure_code"),
        "jobs": {
            k: v
            for k, v in state.get("jobs", {}).items()
            if k in ("sync", "scrub", "media_backup")
        },
        "job_seconds": state.get("job_elapsed_seconds", {}),
        "temperature_warn_c": config["temperature_warn_c"],
        "temperature_pause_c": config["temperature_pause_c"],
        "missed_slots": [
            slot
            for slot, outcome in state.get("backup_history", {}).items()
            if outcome == "missed"
        ][-8:],
        "weekly_slot": state.get("backup_weekly_slot"),
        "updated_at": time.time(),
    }
    monthly = state.get("monthly_verification")
    monthly_path = STATE / "monthly-verification.json"
    if not monthly and state.get("verification_plans"):
        latest = max(state["verification_plans"])
        monthly = state["verification_plans"][latest]
    if not monthly and monthly_path.exists():
        monthly = json.loads(monthly_path.read_text())
    if isinstance(monthly, dict):
        result["monthly_verification"].update(
            verification_month=monthly.get("slot"),
            status=monthly.get("status"),
            finished_at=monthly.get("finished_at"),
            **{key: monthly[key] for key in ("source_backup_slot", "due_date") if key in monthly},
        )
    deferred = state.get('verification_deferred', {}).get((monthly or {}).get('slot'))
    if deferred:
        result['monthly_verification']['due_date'] = deferred
    from maintenance import ZONE

    now = datetime.now(ZONE)
    next_day = now.date() + timedelta(
        days=(WEEKDAYS.index(config["weekday"]) - now.weekday()) % 7
    )
    if next_day == now.date() and now.hour >= 6:
        next_day += timedelta(days=7)
    result["next_session"] = next_day.isoformat() if config["enabled"] else None
    for name in ("last-run", "last-success", "last-health", "last-verify", "progress"):
        path = STATE / (name + ".json")
        if (STATE / (name + "-summary.json")).exists():
            path = STATE / (name + "-summary.json")
        if not path.exists():
            continue
        require(path.stat().st_size <= 1024 * 1024, "Oversized local backup report")
        data = json.loads(path.read_text())
        if name == "progress" and data.get("session") != state.get("session"):
            continue
        allowed = (
            "capacity_shortfall",
            "status",
            "failure_code",
            "updated_at",
            "finished_at",
            "elapsed_seconds",
            "bytes_transferred",
            "files_completed",
            "files_planned",
            "file_bytes",
            "file_size",
            "planned_bytes",
            "average_bytes_per_second",
            "current_bytes_per_second",
            "eta_seconds",
            "capacity_bytes",
            "free_bytes",
            "reserve_bytes",
            "coverage",
            "counts",
        )
        public = {key: data[key] for key in allowed if key in data}
        readings = data.get("health", data if name == "last-health" else {})
        public["health"] = {
            "failed": bool(readings.get("fatal")),
            **{
                key: readings[key]
                for key in (
                    "failed",
                    "max_temperature_c",
                    "samples",
                    "pause_count",
                    "pause_seconds",
                    "temperature_history",
                )
                if key in readings
            },
        }
        active_history = state.get("jobs", {}).get("media_backup") in (
            "pending",
            "running",
        )
        if (
            name in ("last-success", "last-health")
            or (active_history and name == "last-run")
            or (not active_history and name == "progress")
        ):
            public["health"].pop("temperature_history", None)
        for kind in ("initial", "final", "last_good"):
            sample = readings.get(kind, {})
            public["health"][kind] = {
                key: sample[key]
                for key in ("status", "temperature_c", *health.COUNTERS)
                if key in sample
            }
        if name == "progress" and isinstance(data.get("current_file"), str):
            public["current_file"] = "".join(
                c if ord(c) >= 32 and c != "\\" else "?"
                for c in Path(data["current_file"]).name
            )[:160]
        result[name.replace("-", "_")] = public
    return result


def validate_public_status(data: dict) -> dict:
    """Accept only schema-owned numeric/status values across the root SSH boundary."""
    require(isinstance(data, dict), "Backup status must be an object")
    # A root-owned sender is trusted to observe; it is not allowed to publish
    # arbitrary strings, paths, HTML, tokens or control operations to Guard.
    from media_backup_power import ERRORS as power_errors, validate_idle_history

    enums = {
        "weekday": set(WEEKDAYS) | {"after_backup"},
        "operation": {"backup", "verify"},
        "activity": {"backup", "verify"},
        "failure_code": set(FAILURE_LABELS) | {None},
        "power_state": {"active", "idle", "standby", "unknown"},
        "standby_result": {
            "disabled",
            "not_requested",
            "verified",
            "unverified",
            "failed",
            "unsupported",
        },
        "probe_result": {"active", "idle", "standby", "failed", "unsupported"},
        "timer_result": {"configured", "failed", "unsupported"},
        "last_error": power_errors | {None},
        "phase": {"pending", "running", "complete", "failed", "cancelled"},
        "status": {
            "idle",
            "cancelled",
            "pending",
            "running",
            "paused",
            "complete",
            "failed",
            "passed",
            "unavailable",
            "disabled",
            "missed",
        },
        "trigger": {"weekly", "monthly", "manual", "retry", None},
        "result": {"complete", "failed", "cancelled", None},
    }

    def clean(value, key="", depth=0):
        require(depth < 10, "Backup status nesting exceeds bound")
        if key == "idle_watch_events":
            return validate_idle_history(value)
        if key == "idle_watch_enabled":
            require(type(value) is bool, "Invalid USB idle monitoring flag")
            return value
        if value is None or type(value) is bool:
            return value
        if type(value) in (int, float):

            require(
                math.isfinite(value) and 0 <= value <= 10**18,
                "Invalid backup status metric",
            )
            return value
        if isinstance(value, str):
            if key in enums:
                require(value in enums[key], "Invalid backup status label")
            elif key in ("weekly_slot", "next_session", "missed_slot", "source_backup_slot", "due_date"):
                datetime.strptime(value, "%Y-%m-%d")
            elif key == "verification_month":
                require(
                    re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", value),
                    "Invalid monthly verification slot",
                )
            elif key == "current_file":
                require(
                    len(value) <= 160
                    and "/" not in value
                    and "\\" not in value
                    and all(ord(c) >= 32 for c in value),
                    "Invalid public filename",
                )
            elif key == "status":
                require(
                    value
                    in {"passed", "failed", "unavailable", "disabled", "complete"},
                    "Invalid SMART status",
                )
            else:
                require(
                    key == "status" and len(value) < 20, "Unexpected backup status text"
                )
            return value
        if isinstance(value, list):
            require(
                key in ("temperature_history", "missed_slots") and len(value) <= 288,
                "Oversized backup history",
            )
            return [
                clean(
                    item,
                    "missed_slot" if key == "missed_slots" else "",
                    depth=depth + 1,
                )
                for item in value
            ]
        require(
            isinstance(value, dict) and len(value) <= 100,
            "Invalid backup status object",
        )
        allowed = {
            "idle_watch_enabled",
            "idle_watch_events",
            "capacity_shortfall",
            "remaining_files",
            "remaining_bytes",
            "additional_bytes",
            "scratch_bytes",
            "monthly_verification",
            "operation",
            "source_backup_slot",
            "due_date",
            "full_checksums",
            "verification_month",
            "activity",
            "power_management",
            "connected",
            "mounted",
            "power_state",
            "last_known",
            "power_observed_at",
            "mount_observed_at",
            "observed_at",
            "last_wake_at",
            "last_standby_at",
            "last_smart_at",
            "last_temperature_c",
            "last_backup_peak_c",
            "standby_result",
            "last_error",
            "probe_result",
            "timer_result",
            "current_file",
            "result",
            "failure_code",
            "temperature_warn_c",
            "temperature_pause_c",
            "missed_slots",
            "jobs",
            "job_seconds",
            "sync",
            "scrub",
            "media_backup",
            "enabled",
            "weekday",
            "status",
            "trigger",
            "weekly_slot",
            "next_session",
            "updated_at",
            "last_run",
            "last_success",
            "last_health",
            "last_verify",
            "progress",
            "finished_at",
            "elapsed_seconds",
            "bytes_transferred",
            "files_completed",
            "files_planned",
            "file_bytes",
            "file_size",
            "planned_bytes",
            "average_bytes_per_second",
            "current_bytes_per_second",
            "eta_seconds",
            "capacity_bytes",
            "free_bytes",
            "reserve_bytes",
            "coverage",
            "counts",
            "health",
            "failed",
            "max_temperature_c",
            "samples",
            "pause_count",
            "pause_seconds",
            "temperature_history",
            "at",
            "temperature_c",
            "initial",
            "final",
            "last_good",
            "movies",
            "tv_shows",
            *health.COUNTERS,
        }
        count_prefixes = (
            "added_",
            "replaced_",
            "upgraded_",
            "unchanged_",
            "deleted_",
            "evicted_",
            "skipped_",
            "bytes_",
            "copied_",
            "blocked_",
            "backup_only_",
            "upgrade_candidates_",
            "reserve_",
            "movies_coverage_",
            "abandoned_",
            "different_",
            "compared_",
            "checksum_",
            "stale_",
            "reclaimed_",
        )
        return {
            k: clean(v, "phase" if key == "jobs" else k, depth + 1)
            for k, v in value.items()
            if k in allowed or (isinstance(k, str) and k.startswith(count_prefixes))
        }

    result = clean(data)
    require(len(json.dumps(result)) <= 48000, "Oversized public backup status")
    return result


def independent_health(config: dict, *, scheduled=False, allow_wake=None) -> dict:
    """Daily USB health never takes the production maintenance lock or controls jobs."""
    if not config["enabled"] or not config["daily_health_enabled"]:
        return {"status": "disabled"}
    from maintenance import ZONE, private_directory

    private_directory(STATE)
    now = datetime.now(ZONE)
    from media_backup_common import notification_context

    notification_context(scope="daily-usb-" + now.date().isoformat())
    path = STATE / "daily-slot.json"
    if scheduled:
        if now.strftime("%H:%M") != config["daily_health_time"]:
            return {"status": "not_due"}
        if (
            path.exists()
            and json.loads(path.read_text()).get("date") == now.date().isoformat()
        ):
            return {"status": "already_checked"}
    try:
        with backup_lock():
            if scheduled:
                atomic_json(
                    path, {"date": now.date().isoformat(), "attempted_at": time.time()}
                )
            from media_backup_power import (
                policy,
                probe,
                wake,
                record_health,
                monitoring_notice,
                save as save_power,
            )

            settings = policy(config)
            can_wake = (
                (
                    settings["daily_smart_allow_wake"]
                    if scheduled
                    else settings["manual_smart_allow_wake"]
                )
                if allow_wake is None
                else allow_wake
            )
            if settings["enabled"]:
                if can_wake:
                    wake(config)
                else:
                    observed = probe(config)
                    if observed.get("power_state") not in ("active", "idle"):
                        # No measurement was taken. Preserve reports/baselines verbatim.
                        if observed.get("power_state") != "standby":
                            monitoring_notice(
                                config, observed.get("last_error") or "probe_failed"
                            )
                        return {
                            "status": (
                                "standby"
                                if observed.get("power_state") == "standby"
                                else "monitoring_unavailable"
                            ),
                            "power_management": observed,
                        }
            query_config = (
                dict(config, _smart_no_wake=True)
                if settings["enabled"] and not can_wake
                else config
            )
            monitor = health.HealthMonitor(query_config, daily=True)
            monitor.sample()
            deferred = getattr(monitor, "deferred", None)
            if deferred:
                mode = deferred.get("power_state", "unknown")
                save_power(
                    config,
                    power_state=mode,
                    probe_result="standby" if mode == "standby" else "unsupported",
                )
                if mode != "standby":
                    monitoring_notice(config, "probe_unsupported")
                return deferred
            report = monitor.report()
            record_health(config, monitor.latest)
            report["finished_at"] = time.time()
            atomic_json(STATE / "last-health.json", report)
            return report
    except BackupError as exc:
        if "is active" in str(exc):
            # An active backup owns the SMART monitor. No duplicate query.
            return {"status": "active_monitor"}
        raise


def preview(config: dict, *, verify=False, full=False) -> dict:
    """Read inventories without modifying backup metadata or source data."""
    previous = Path.cwd()
    try:
        with backup_lock():
            mirror = engine.Mirror(config, plan=True)
            if verify:
                mirror.verify(full)
            else:
                mirror.sync()
            return dict(mirror.stats)
    finally:
        os.chdir(previous)


def register(config_path: Path, mounts: list[str], mountpoint: str) -> dict:
    """Explicitly register identities and adopt ordinary root-v1 directories in place."""
    from maintenance import root_config, atomic_json as save_config

    current = root_config(config_path)
    config = configuration(current.get("media_backup"))
    require(not config["enabled"], "Disable backups before changing registration")
    with backup_lock():
        sources = {
            k: engine.source_identity(path) for k, path in config["sources"].items()
        }
        require(
            not engine.overlaps(*(item["realpath"] for item in sources.values())),
            "Sources overlap",
        )
        config["source_mounts"] = sources
        config["required_mounts"] = {
            str(Path(path).resolve(strict=True)): engine.identity(
                engine.mount_info(path, True)
            )
            for path in mounts
        }
        config["backup_mount"] = mountpoint
        mounted = engine.mount_info(mountpoint, True)
        config["backup_uuid"] = mounted.get("uuid", "")
        root, _ = engine.backup_mount(config)
        paths = engine.check_sources(config)
        engine.check_branches(config)
        require(
            all(
                not engine.overlaps(path, root)
                and path.stat().st_dev != root.stat().st_dev
                for path in paths.values()
            ),
            "USB backup overlaps production source",
        )
        for path in paths.values():
            require(engine.inventory(path)[0], "Source inventory is empty")
        for category in engine.CATEGORIES:
            path = root / category
            if not path.exists():
                path.mkdir(mode=0o750)
            require(
                path.is_dir()
                and not path.is_symlink()
                and path.stat().st_dev == root.stat().st_dev,
                "Unsafe destination category",
            )
        metadata = root / engine.META_NAME
        marker = metadata / engine.MARKER
        if metadata.exists() or metadata.is_symlink():
            require(
                metadata.is_dir() and not metadata.is_symlink(),
                "Unsafe USB metadata directory",
            )
            require(
                marker.is_file()
                and not marker.is_symlink()
                and marker.read_text().strip() == config["backup_uuid"],
                "Existing USB metadata ownership marker differs",
            )
        else:
            metadata.mkdir(mode=0o700)
            with marker.open("x") as stream:
                stream.write(config["backup_uuid"] + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(marker, 0o600)
        stage = metadata / "staging"
        if not stage.exists():
            stage.mkdir(mode=0o700)
        require(stage.is_dir() and not stage.is_symlink(), "Unsafe staging directory")
        current["media_backup"] = config
        save_config(config_path, current, 0o600)
        return config


def cancel(directory: Path) -> None:
    """Cancel the exact worker with a pidfd; kernel-blocked writes retain the hold."""
    state = json.loads((directory / "state.json").read_text())
    require(
        state.get("active") and state.get("jobs", {}).get("media_backup") == "running",
        "No active backup worker",
    )
    identity = state.get("backup_process")
    require(process_alive(identity), "Worker already exited; use backup-recover")
    descriptor = os.pidfd_open(identity["pid"])
    try:
        require(
            process_alive(identity), "Worker identity changed; cancellation refused"
        )
        signal.pidfd_send_signal(descriptor, signal.SIGTERM)
    finally:
        os.close(descriptor)


def manual(
    coordinator, *, retry=False, allow_large_delete=False, allow_tv_eviction=False
) -> None:
    """Enter a new hold without repeating sync/scrub or consuming Thursday's slot."""
    from maintenance import ZONE

    require(
        not coordinator.state or not coordinator.state["active"],
        "Maintenance is active; finish or recover it first",
    )
    if retry:
        require(
            coordinator.state and coordinator.state.get("backup_result") == "failed",
            "No failed backup to retry",
        )
    require(
        coordinator.backup_settings["enabled"],
        "Enable and register media backups first",
    )
    prior = coordinator.state or {}
    retry_verification = dict(prior.get("monthly_verification", {})) if retry and prior.get("operation") == "verify" else None
    daily_date = prior.get(
        "last_daily_date", prior.get("date") if not prior.get("backup_only") else None
    )
    coordinator.prepare(datetime.now(ZONE))
    coordinator.state.update(
        jobs={"sync": "complete", "media_backup": "pending"},
        backup_only=True,
        operation="verify" if retry_verification else "backup",
        last_daily_date=daily_date,
        backup_trigger="retry" if retry else "manual",
        scrub_policy_pending=False,
        backup_allow_large_delete=allow_large_delete,
    )
    coordinator.state.pop("backup_weekly_slot", None)
    monthly = coordinator.state.pop("monthly_verification", None)
    if (
        monthly and not monthly.get("manifest_id")
        and coordinator.state.get("verification_history", {}).get(monthly["slot"])
        == "pending"
    ):
        coordinator.state["verification_history"].pop(monthly["slot"])
    coordinator.state.pop("verification_candidate", None)
    if retry_verification:
        retry_verification.update(status="pending")
        coordinator.state["monthly_verification"] = retry_verification
        coordinator.state["verification_history"][retry_verification["slot"]] = "pending"
        coordinator.state.setdefault("verification_plans", {})[retry_verification["slot"]] = dict(retry_verification)
    # prepare() may reserve today's automatic slot; a manual run never consumes it.
    history = coordinator.state["backup_history"]
    today = datetime.now(ZONE).date().isoformat()
    if history.get(today) == "pending":
        history.pop(today)
    if allow_tv_eviction:
        coordinator.state["media_backup_config"]["allow_tv_eviction_for_movies"] = True
    coordinator.save()
    coordinator.stop_writers()
    coordinator.state["manual_precheck_required"] = True
    coordinator.save()
    coordinator.finish_backup_phase()
    coordinator.restore()


def recover(coordinator) -> None:
    """Explicitly retire an interrupted worker only after process and lock absence."""
    require(not (coordinator.state or {}).get('cancellation'),
            'Session cancellation is in progress; resume the confirmed cancellation instead')
    require(
        coordinator.state
        and coordinator.state["active"]
        and coordinator.state["jobs"].get("media_backup") == "running",
        "No interrupted backup phase",
    )
    with backup_lock(), array_job_lock():
        identity = coordinator.state.get("backup_process")
        if identity is not None:
            require(
                not process_alive(identity),
                "Worker may still be writing; hold retained",
            )
        # Without a committed identity the handshake could never authorize the
        # worker; both free inherited locks additionally prove it has exited.
        coordinator.state["backup_process_terminated"] = True
        report_path = STATE / ("last-verify.json" if coordinator.state.get("operation") == "verify" else "last-run.json")
        report = json.loads(report_path.read_text()) if report_path.exists() else {}
        if report.get("session") != coordinator.state["session"]:
            report = {}
        confirmed = (
            coordinator.state.get("backup_worker_result") == "complete"
            and coordinator.state.get("backup_worker_exit_code") == 0
            and report.get("session") == coordinator.state["session"]
            and report.get("status") == "complete"
        )
        expected_monthly = coordinator.state.get("monthly_verification") or {}
        if expected_monthly.get("manifest_id"):
            observed_monthly = report.get("monthly_verification") or {}
            confirmed = confirmed and all(observed_monthly.get(key) == expected_monthly[key]
                for key in ("slot", "manifest_id", "source_backup_slot", "due_date", "full_checksums"))
        coordinator.state["backup_result"] = "complete" if confirmed else "failed"
        slot = coordinator.state.get("backup_weekly_slot")
        if slot:
            coordinator.state["backup_history"][slot] = coordinator.state[
                "backup_result"
            ]
        verification = coordinator.state.get("monthly_verification")
        if verification:
            verification["status"] = ((report.get("monthly_verification") or {}).get("status", "failed")
                                       if confirmed else "failed")
            coordinator.state["verification_history"][verification["slot"]] = verification["status"]
            if verification.get("manifest_id"):
                coordinator.state.setdefault("verification_plans", {})[verification["slot"]] = dict(verification)
        if confirmed and coordinator.state.get('verification_candidate'):
            reserve_monthly_verification(coordinator, report)
        if confirmed:
            from media_backup_power import policy, save as save_power, public_status

            if policy(coordinator.state["media_backup_config"])["enabled"]:
                save_power(
                    coordinator.state["media_backup_config"],
                    last_error="power_recovery_required",
                    standby_result="not_requested",
                )
                report["power_management"] = public_status(
                    coordinator.state["media_backup_config"]
                )
                atomic_json(report_path, report)
                notify(
                    "USB backup power warning",
                    "Backup data completed before coordinator interruption. Power cleanup is unverified; inspect power status after safe restoration.",
                    1,
                )
        coordinator.state["jobs"]["media_backup"] = "complete"
        coordinator.state["smart_check_pending"] = True
        coordinator.save()
    coordinator.restore()


def assert_no_snapraid() -> None:
    """Refuse external SnapRAID work as well as coordinator-owned job overlap."""
    for path in Path("/proc").iterdir():
        if not path.name.isdigit() or int(path.name) == os.getpid():
            continue
        try:
            arguments = (path / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            raise BackupError("Cannot verify SnapRAID process absence") from exc
        names = [
            Path(os.fsdecode(argument)).name for argument in arguments[:3] if argument
        ]
        require(
            not any(
                name
                in (
                    "snapraid",
                    "snapraid-guarded",
                    "snapraid-guarded-sync",
                    "snapraid-guarded-scrub",
                )
                for name in names
            ),
            "SnapRAID or a guarded operation remains running",
        )
